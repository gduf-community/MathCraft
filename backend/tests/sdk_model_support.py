"""Offline SDK model for tests that exercise the application's actual Runner and tools."""

import ast
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from agents import Model, ModelResponse, ModelSettings, Tool, Usage
from agents.items import TResponseInputItem, TResponseStreamEvent
from openai.types.responses import (
    ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText,
)

from app.services.rag import llm, slots
from app.services.rag.modes import MODE_LABELS


@dataclass(frozen=True)
class SdkCall:
    """The instructions, Responses input and tool names seen by the model on one turn."""

    instructions: str
    input: str | list[TResponseInputItem]
    tools: tuple[str, ...]
    settings: ModelSettings

    def messages(self) -> list[dict]:
        """Adapt Responses messages for existing prompt-oriented test fixtures."""
        result = [{"role": "system", "content": self.instructions}] if self.instructions else []
        if isinstance(self.input, str):
            return [*result, {"role": "user", "content": self.input}]
        return [*result, *[item for item in self.input if "role" in item and "content" in item]]


def _question_arguments(call: SdkCall) -> dict:
    """Replay the SDK request through the legacy slot fixture's prompt builder."""
    assert isinstance(call.input, list)
    content = next(
        item["content"] for item in reversed(call.input)
        if item.get("role") == "user" and "content" in item
    )
    images = []
    if isinstance(content, list):
        images = [part["image_url"] for part in content if part["type"] == "input_image"]
        content = next(part["text"] for part in content if part["type"] == "input_text")
    payload = json.loads(content)
    extracted = slots.extract_slots(payload["message"], payload["history"], images=images)
    requirements = slots._coerce_extracted(extracted).copy()
    if requirements.get("types"):
        requirements["types"] = slots._norm_types(requirements["types"])
    return {"requirements": requirements}


def _intent_arguments(call: SdkCall) -> dict:
    mode = next(mode for mode, label in MODE_LABELS.items() if f"「{label}」模式" in call.instructions)
    return {"intent": mode, "confidence": "high", "reason": "继续当前模式", "need_confirm": False,
            "reply": "", "slots": None}


def question_strategy_state(call: SdkCall) -> dict:
    """Read the business feedback visible to the offline strategy model."""
    assert isinstance(call.input, list)
    for item in reversed(call.input):
        if item.get("type") == "function_call_output":
            try:
                return json.loads(item["output"])
            except json.JSONDecodeError:
                return ast.literal_eval(item["output"])
    return json.loads(call.input[0]["content"])


def _question_strategy_arguments(call: SdkCall) -> dict:
    state = question_strategy_state(call)
    if state.get("error") == "用户已确认只交付现有可用原题，不再生成。":
        return {"decision": {"action": "deliver"}}
    missing = [group for group in state["groups"] if group["missing"]
               and group["remaining_generations"]]
    if not missing:
        return {"decision": {"action": "deliver"}}
    group = max(missing, key=lambda group: group["remaining_generations"])
    allowed = state["task"]["allowed_sources"]
    source = allowed[0]
    if state["task"].get("original_shortage_choice") == "fill_with_variants" and (
        state["task"].get("resuming_originals") or state.get("error") or any(
            count for reason, count in group["generation_events"].items()
            if reason != "首轮候选产出不足"
        )
    ):
        source = "variant_data"
    return {"decision": {
        "action": "generate", "kind": group["type"], "difficulty": group["difficulty"],
        "count": min(100, group["missing"]), "source_mode": source,
    }}


class FakeSdkModel(Model):
    """Return SDK response items and retain each model request for mode isolation assertions."""

    def __init__(self) -> None:
        self.calls: list[SdkCall] = []
        self._handlers: dict[str, Callable[[SdkCall], dict]] = {}
        self._replies: dict[str, Callable[[SdkCall], str]] = {}
        self.reply_fallback: Callable[[SdkCall], str] = lambda _: "你好。"
        self._defaults: dict[str, Callable[[SdkCall], dict]] = {
            "record_intent": _intent_arguments,
            "question_strategy_step": _question_strategy_arguments,
            "request_questions": _question_arguments,
            "verify_question_symbolically": lambda _: {},
            "answer_from_material": lambda _: {"related": True, "answer": "根据材料可知。", "coverage": ""},
            "query_data": lambda _: {"queries": [{"entity": "favorites", "aggregate": "count",
                                                "selection": {}}]},
            "finish_data": lambda _: {"result_ids": []},
        }

    def on_tool(self, name: str, handler: Callable[[SdkCall], dict]) -> None:
        """Select an offered tool and compute its arguments from the raw model request."""
        self._handlers[name] = handler

    def on_reply(self, instruction: str, handler: Callable[[SdkCall], str]) -> None:
        """Return a final text response for a task identified by its instructions."""
        self._replies[instruction] = handler

    @asynccontextmanager
    async def open_model(self, runtime: llm.LlmRuntime) -> AsyncIterator[Model]:
        """Provide this test's model on the caller's event loop."""
        yield self

    async def get_response(
        self, system_instructions: str | None, input: str | list[TResponseInputItem],
        model_settings: ModelSettings, tools: list[Tool], **kwargs,
    ) -> ModelResponse:
        """Let Runner execute the selected tool or deliver a plain conversational response."""
        call = SdkCall(system_instructions or "", input, tuple(tool.name for tool in tools), model_settings)
        self.calls.append(call)
        call_id = uuid4().hex
        optional_pdf_tools = {"read_original_pdf_pages", "record_pdf_correction"}
        if not tools or (set(call.tools) <= optional_pdf_tools
                         and not any(name in self._handlers for name in call.tools)):
            reply = next((self._replies[key] for key in self._replies if key in call.instructions), None)
            item = ResponseOutputMessage(
                id=call_id, role="assistant", type="message", status="completed",
                content=[ResponseOutputText(type="output_text", text=(reply or self.reply_fallback)(call), annotations=[])],
            )
        else:
            handlers = self._defaults | self._handlers
            priority = [*reversed(self._handlers), *self._defaults]
            if "finish_data" in call.tools and isinstance(input, list) and any(
                item.get("type") == "function_call_output" for item in input
            ):
                priority.insert(0, "finish_data")
            name = next((name for name in priority if name in call.tools), None)
            if name is None:
                raise AssertionError(f"没有为 SDK 工具配置测试回复：{call.tools}")
            item = ResponseFunctionToolCall(
                type="function_call", call_id=call_id, name=name,
                arguments=json.dumps(handlers[name](call), ensure_ascii=False),
            )
        return ModelResponse(output=[item], usage=Usage(requests=1), response_id=None)

    def stream_response(self, *args, **kwargs) -> AsyncIterator[TResponseStreamEvent]:
        """Surface unexpected streaming calls in these non-streaming chat tests."""
        raise AssertionError("本轮测试未配置 SDK 流式响应")
