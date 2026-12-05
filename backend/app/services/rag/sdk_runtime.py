"""Run a bounded Agents SDK turn with the authenticated account's model settings."""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TypeVar
from urllib.parse import urlsplit

from agents import (
    Agent, AgentOutputSchemaBase, FunctionTool, FunctionToolResult, Handoff, Model, ModelResponse,
    ModelSettings, ModelTracing, RunConfig, RunContextWrapper, RunHooks, Runner, RunResult, Tool,
    ToolsToFinalOutputResult,
)
from agents.exceptions import AgentsException
from agents.items import TResponseInputItem
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import APIStatusError, AsyncOpenAI, OpenAIError
from openai.types.responses import ResponseInputMessageContentListParam, ResponsePromptParam

from app.config import settings
from app.evaluation.capture import capture_enabled, finish_span, span_parent, start_span
from app.services import latex_utils
from app.services.generation_cancellation import check_cancellation
from app.services.rag import llm
from app.services.rag.model_logging import private_model_logs
from app.services.run_events import AgentMetadataClient


def user_input(text: str, images: list[str] | None) -> TResponseInputItem:
    """Build a multimodal SDK message without changing the original attachment order."""
    if not images:
        return {"role": "user", "content": text}
    parts: ResponseInputMessageContentListParam = [
        {"type": "input_text", "text": text},
    ]
    for image in images:
        parts.append({"type": "input_image", "detail": "auto", "image_url": image})
    return {"role": "user", "content": parts}


class _ChatCompletionsModel(OpenAIChatCompletionsModel):
    def __init__(self, runtime: llm.LlmRuntime, client: AsyncOpenAI) -> None:
        super().__init__(runtime.model, client)
        self._runtime = runtime
        url = urlsplit(str(client.base_url))
        self._official_openai = url.scheme == "https" and url.hostname == "api.openai.com"
        self.cancel_check: Callable[[], None] | None = None
        self.thinking: bool | None = None

    async def get_response(
        self, system_instructions: str | None, input: str | list[TResponseInputItem],
        model_settings: ModelSettings, tools: list[Tool], output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff], tracing: ModelTracing, previous_response_id: str | None = None,
        conversation_id: str | None = None, prompt: ResponsePromptParam | None = None,
    ) -> ModelResponse:
        """Apply provider settings within the current model call, before tools can run."""
        get_response = super().get_response

        async def request(options: ModelSettings) -> ModelResponse:
            async with llm.async_model_call_slot():
                if self.cancel_check is not None:
                    await asyncio.to_thread(self.cancel_check)
                return await get_response(
                    system_instructions, input, options, tools, output_schema, handoffs, tracing,
                    previous_response_id=previous_response_id, conversation_id=conversation_id,
                    prompt=prompt,
                )

        limit = model_settings.max_tokens
        if self._official_openai:
            extra_args = model_settings.extra_args
            if limit is not None:
                extra_args = {**(extra_args or {}), "max_completion_tokens": limit}
            return await request(replace(
                model_settings, store=False, max_tokens=None, extra_args=extra_args,
            ))
        if self.thinking is None:
            return await request(model_settings)

        probe = llm.ThinkingProbe(self._runtime, enabled=self.thinking)
        for index in probe.order:
            extra_body = probe.extra_body(index)
            options = model_settings if extra_body is None else replace(
                model_settings, extra_body=extra_body,
            )
            try:
                response = await request(options)
            except APIStatusError as exc:
                if not probe.retry_after(index, exc):
                    raise
                continue
            probe.accepted(index)
            return response
        raise RuntimeError("No disable-thinking request was attempted")


@asynccontextmanager
async def open_model(runtime: llm.LlmRuntime) -> AsyncIterator[Model]:
    """Keep async connections on the event loop that owns this request."""
    if not runtime.api_key:
        raise llm.LLMError(llm.MISSING_KEY)
    async with AsyncOpenAI(
        api_key=runtime.api_key, base_url=runtime.base_url, max_retries=0,
        timeout=float(settings.llm_timeout_seconds), http_client=AgentMetadataClient(runtime.model),
    ) as client:
        yield _ChatCompletionsModel(runtime, client)


_CANCEL_POLL_SECONDS = 0.25


class _CancellationHooks(RunHooks):
    def __init__(self, check: Callable[[], None]) -> None:
        self.check = check

    async def on_llm_start(
        self, context: RunContextWrapper, agent: Agent, system_prompt: str | None,
        input_items: list[TResponseInputItem],
    ) -> None:
        await asyncio.to_thread(self.check)


async def _run_turn(
    agent: Agent, input_items: str | list[TResponseInputItem],
    cancel_check: Callable[[], None] | None,
) -> RunResult:
    if not capture_enabled():
        return await _execute_turn(agent, input_items, cancel_check)
    from app.evaluation.sdk_capture import EvaluationHooks, captured_agent, is_cancellation, snapshot

    text, images = snapshot({"instructions": agent.instructions, "messages": input_items})
    span = start_span("agent", agent.name, text, image_count=images)
    if span is None:
        return await _execute_turn(agent, input_items, cancel_check)
    with span_parent(span):
        try:
            result = await _execute_turn(
                captured_agent(agent), input_items, cancel_check, EvaluationHooks(cancel_check),
            )
        except BaseException as exc:
            finish_span(span, None, status="canceled" if is_cancellation(exc) else "error")
            raise
        text, images = snapshot(result.final_output)
        finish_span(span, text, image_count=images)
        return result


async def _execute_turn(
    agent: Agent, input_items: str | list[TResponseInputItem],
    cancel_check: Callable[[], None] | None, hooks: RunHooks | None = None,
) -> RunResult:
    run = Runner.run(
        agent, input_items, max_turns=5,
        hooks=hooks or (_CancellationHooks(cancel_check) if cancel_check is not None else None),
        run_config=RunConfig(tracing_disabled=True, trace_include_sensitive_data=False),
    )
    if cancel_check is None:
        return await run

    task = asyncio.create_task(run)
    try:
        while not task.done():
            done, _ = await asyncio.wait({task}, timeout=_CANCEL_POLL_SECONDS)
            if not done:
                await asyncio.to_thread(cancel_check)
    except BaseException:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise
    return task.result()


@private_model_logs()
def run_agent(
    name: str, instructions: str, input_items: str | list[TResponseInputItem],
    api_key: str | None, tools: list[FunctionTool], *, terminal_tools: list[str] | None = None,
    max_output_tokens: int | None = None, cancel_check: Callable[[], None] | None = None,
    first_tool: str | None = None, temperature: float | None = None,
) -> object:
    """Return the validated terminal tool result, or a conversational text answer."""
    terminal_names = frozenset(terminal_tools or ())

    async def invoke(runtime: llm.LlmRuntime) -> object:
        terminal_outputs: list[object] = []

        def finish_on_tool(
            _context: RunContextWrapper, results: list[FunctionToolResult],
        ) -> ToolsToFinalOutputResult:
            terminal = [result for result in results if result.tool.name in terminal_names]
            if not terminal:
                return ToolsToFinalOutputResult(is_final_output=False)
            if len(terminal) != 1:
                raise llm.LLMError("模型未返回唯一的工具操作")
            terminal_outputs.append(terminal[0].output)
            return ToolsToFinalOutputResult(is_final_output=True, final_output="")

        async with open_model(runtime) as model:
            if isinstance(model, _ChatCompletionsModel):
                model.cancel_check = cancel_check
                model.thinking = False if max_output_tokens is not None else None
            agent: Agent = Agent(
                name=name, instructions=instructions, model=model, tools=list(tools),
                model_settings=ModelSettings(
                    parallel_tool_calls=False, max_tokens=max_output_tokens, tool_choice=first_tool,
                    temperature=temperature,
                ),
                tool_use_behavior=finish_on_tool if terminal_names else "run_llm_again",
            )
            output = (await _run_turn(agent, input_items, cancel_check)).final_output
            if not terminal_names:
                return output
            if not terminal_outputs:
                raise llm.LLMError("模型未返回唯一的工具操作")
            return terminal_outputs[0]

    check_cancellation(cancel_check)
    runtime = llm.resolve_llm_runtime(api_key)
    result, _ = _run_with_platform_retry(invoke, runtime, cancel_check)
    return result


_T = TypeVar("_T")


def _run_with_platform_retry(
    invoke: Callable[[llm.LlmRuntime], Coroutine[object, object, _T]],
    runtime: llm.LlmRuntime, cancel_check: Callable[[], None] | None,
) -> tuple[_T, llm.LlmRuntime]:
    try:
        try:
            return asyncio.run(invoke(runtime)), runtime
        except OpenAIError as exc:
            fallback = llm.platform_retry(runtime, exc)
            if fallback is None:
                raise
            check_cancellation(cancel_check)
            return asyncio.run(invoke(fallback)), fallback
    except (OpenAIError, AgentsException) as exc:
        raise llm.LLMError(llm.friendly_error(exc)) from None
    finally:
        check_cancellation(cancel_check)



@private_model_logs()
def run_json_agent(
    name: str, instructions: str, input_items: str | list[TResponseInputItem],
    api_key: str | None, *, tools: list[FunctionTool] | None = None,
    max_output_tokens: int | None = None, temperature: float = 0.7, thinking: bool | None = None,
    cancel_check: Callable[[], None] | None = None, first_tool: str | None = None,
    retries: int = 0, budget_escalations: int = 0,
) -> dict:
    """Run an SDK agent in JSON-object mode, with opt-in format retries on invalid output."""
    check_cancellation(cancel_check)
    runtime = llm.resolve_llm_runtime(api_key)
    offered_tools: list[Tool] = list(tools or ())
    budget = max_output_tokens
    messages: str | list[TResponseInputItem] = input_items

    async def invoke(active_runtime: llm.LlmRuntime) -> object:
        async with open_model(active_runtime) as model:
            if isinstance(model, _ChatCompletionsModel):
                model.cancel_check = cancel_check
                model.thinking = thinking
            agent: Agent = Agent(
                name=name, instructions=instructions, model=model, tools=offered_tools,
                model_settings=ModelSettings(
                    parallel_tool_calls=False, max_tokens=budget, temperature=temperature,
                    extra_args={"response_format": {"type": "json_object"}},
                    tool_choice=first_tool,
                ),
            )
            return (await _run_turn(agent, messages, cancel_check)).final_output

    while True:
        check_cancellation(cancel_check)
        output, runtime = _run_with_platform_retry(invoke, runtime, cancel_check)
        content = output if isinstance(output, str) else ""
        fenced = re.fullmatch(r"```[A-Za-z]*\s*(.*?)\s*```", content.strip(), re.DOTALL)
        json_content = fenced[1] if fenced else content
        try:
            data = json.loads(latex_utils.escape_bare_commands_in_json(json_content))
            if not isinstance(data, dict):
                raise json.JSONDecodeError("顶层必须是 JSON 对象", content, 0)
            return data
        except json.JSONDecodeError as exc:
            check_cancellation(cancel_check)
            temperature = 0.3
            if budget and budget_escalations > 0:
                budget_escalations -= 1
                budget = int(budget * 1.6)
            elif retries > 0:
                retries -= 1
                previous = [user_input(messages, None)] if isinstance(messages, str) else messages
                messages = [
                    *previous,
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": (
                        f"上面的输出无法解析为 JSON（错误：{exc}）。请严格只输出合法 JSON。"
                    )},
                ]
            else:
                raise llm.LLMError(llm._INVALID_JSON) from None
