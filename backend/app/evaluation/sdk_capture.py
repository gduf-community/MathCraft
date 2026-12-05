"""Opt-in SDK instrumentation for approved text-only offline evaluation runs."""

import asyncio
import json
from collections.abc import Callable
from copy import copy

from agents import Agent, FunctionTool, ModelResponse, RunContextWrapper, RunHooks, Tool
from agents.items import TResponseInputItem
from agents.tool_context import ToolContext
from pydantic import BaseModel

from app.evaluation.capture import finish_span, span_parent, start_span
from app.evaluation.schema import TraceSpan
from app.services.generation_cancellation import GenerationCanceled


def is_cancellation(error: BaseException) -> bool:
    """Recognize cooperative cancellation even when the SDK wraps a tool exception."""
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (asyncio.CancelledError, GenerationCanceled)):
            return True
        current = current.__cause__ or current.__context__
    return False


def snapshot(value: object) -> tuple[str, int]:
    """Serialize evidence without object reprs, reasoning blocks or image payloads."""
    images = 0

    def clean(item: object) -> object:
        nonlocal images
        if isinstance(item, BaseModel):
            return clean(item.model_dump(mode="json"))
        if isinstance(item, dict):
            if item.get("type") in ("input_image", "image_url", "image", "output_image"):
                images += 1
                return {"type": "image_omitted"}
            if item.get("type") == "reasoning":
                return {"type": "reasoning_omitted"}
            return {key: clean(part) for key, part in item.items()}
        if isinstance(item, (list, tuple)):
            return [clean(part) for part in item]
        if item is None or isinstance(item, (str, int, float, bool)):
            return item
        return {"unsupported_type": type(item).__name__}

    result = clean(value)
    return (result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)), images


class EvaluationHooks(RunHooks):
    """Capture model decisions while preserving cancellation before each model request."""

    def __init__(self, cancel_check: Callable[[], None] | None) -> None:
        self.cancel_check = cancel_check
        self._llm_span: TraceSpan | None = None

    async def on_llm_start(
        self, context: RunContextWrapper, agent: Agent, system_prompt: str | None,
        input_items: list[TResponseInputItem],
    ) -> None:
        """Record exactly the text input presented to this model invocation."""
        if self.cancel_check is not None:
            await asyncio.to_thread(self.cancel_check)
        text, images = snapshot({"instructions": system_prompt, "messages": input_items})
        self._llm_span = start_span("llm", agent.name, text, image_count=images)

    async def on_llm_end(
        self, context: RunContextWrapper, agent: Agent, response: ModelResponse,
    ) -> None:
        """Record message and tool-call decisions, excluding private reasoning."""
        if self._llm_span is not None:
            text, images = snapshot(response.output)
            finish_span(self._llm_span, text, image_count=images)
            self._llm_span = None


def captured_tool(tool: FunctionTool) -> FunctionTool:
    """Wrap a copy so nested agents inherit the executing tool's span."""
    original = tool.on_invoke_tool

    async def invoke(context: ToolContext, arguments: str) -> object:
        span = start_span("tool", tool.name, arguments, call_id=context.tool_call_id)
        if span is None:
            return await original(context, arguments)
        with span_parent(span):
            try:
                output = await original(context, arguments)
            except BaseException as exc:
                finish_span(span, None, status="canceled" if is_cancellation(exc) else "error")
                raise
            text, images = snapshot(output)
            finish_span(span, text, image_count=images)
            return output

    captured = copy(tool)
    captured.on_invoke_tool = invoke
    return captured


def captured_agent(agent: Agent) -> Agent:
    """Keep original agents and tool definitions unchanged outside this isolated run."""
    tools: list[Tool] = [
        captured_tool(tool) if isinstance(tool, FunctionTool) else tool for tool in agent.tools
    ]
    return agent.clone(tools=tools)
