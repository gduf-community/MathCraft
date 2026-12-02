"""Offline SDK model for tests that exercise the application's actual Runner and tools."""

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


def _question_arguments(call: SdkCall) -> dict:
    """Replay the SDK request through the legacy slot fixture's prompt builder."""
    assert isinstance(call.input, list)
    content = call.input[-1]["content"]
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


class FakeSdkModel(Model):
    """Return SDK response items and retain each model request for mode isolation assertions."""

    def __init__(self) -> None:
        self.calls: list[SdkCall] = []
        self._handlers: dict[str, Callable[[SdkCall], dict]] = {}
        self._defaults: dict[str, Callable[[SdkCall], dict]] = {
            "record_intent": _intent_arguments,
            "request_questions": _question_arguments,
            "answer_from_material": lambda _: {"related": True, "answer": "根据材料可知。", "coverage": ""},
            "query_data": lambda _: {"queries": [{"entity": "favorites", "aggregate": "count",
                                                "selection": {}}]},
        }

    def on_tool(self, name: str, handler: Callable[[SdkCall], dict]) -> None:
        """Select an offered tool and compute its arguments from the raw model request."""
        self._handlers[name] = handler

    @asynccontextmanager
    async def open_model(self, runtime: llm.LlmRuntime) -> AsyncIterator[Model]:
        """Provide this test's model on the caller's event loop."""
        yield self

    async def get_response(
        self, system_instructions: str | None, input: str | list[TResponseInputItem],
        model_settings: ModelSettings, tools: list[Tool], **kwargs,
    ) -> ModelResponse:
        """Let Runner execute the selected tool or deliver a plain conversational response."""
        call = SdkCall(system_instructions or "", input, tuple(tool.name for tool in tools))
        self.calls.append(call)
        call_id = uuid4().hex
        if not tools:
            item = ResponseOutputMessage(
                id=call_id, role="assistant", type="message", status="completed",
                content=[ResponseOutputText(type="output_text", text="你好。", annotations=[])],
            )
        else:
            handlers = self._defaults | self._handlers
            priority = [*reversed(self._handlers), *self._defaults]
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
