"""Run a bounded Agents SDK turn with the authenticated account's model settings."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from urllib.parse import urlsplit

from agents import (
    Agent, AgentOutputSchemaBase, FunctionTool, Handoff, Model, ModelResponse, ModelSettings,
    ModelTracing, RunConfig, RunContextWrapper, RunHooks, Runner, RunResult, Tool,
)
from agents.exceptions import AgentsException
from agents.items import TResponseInputItem, ToolCallItem, ToolCallOutputItem
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai import APIStatusError, AsyncOpenAI, OpenAIError
from openai.types.responses import ResponseInputMessageContentListParam, ResponsePromptParam

from app.config import settings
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

    async def get_response(
        self, system_instructions: str | None, input: str | list[TResponseInputItem],
        model_settings: ModelSettings, tools: list[Tool], output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff], tracing: ModelTracing, previous_response_id: str | None = None,
        conversation_id: str | None = None, prompt: ResponsePromptParam | None = None,
    ) -> ModelResponse:
        """Apply provider settings within the current model call, before tools can run."""
        get_response = super().get_response

        async def request(options: ModelSettings) -> ModelResponse:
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
        if limit is None:
            return await request(model_settings)

        probe = llm.ThinkingOffProbe(self._runtime)
        for index in probe.order:
            if self.cancel_check is not None:
                await asyncio.to_thread(self.cancel_check)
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
    run = Runner.run(
        agent, input_items, max_turns=5,
        hooks=_CancellationHooks(cancel_check) if cancel_check is not None else None,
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
) -> object:
    """Return the validated terminal tool result, or a conversational text answer."""
    async def invoke(runtime: llm.LlmRuntime) -> object:
        async with open_model(runtime) as model:
            if isinstance(model, _ChatCompletionsModel):
                model.cancel_check = cancel_check
            agent: Agent = Agent(
                name=name, instructions=instructions, model=model, tools=list(tools),
                model_settings=ModelSettings(
                    parallel_tool_calls=False, max_tokens=max_output_tokens,
                ),
                tool_use_behavior={"stop_at_tool_names": terminal_tools}
                if terminal_tools else "run_llm_again",
            )
            result = await _run_turn(agent, input_items, cancel_check)
            if not terminal_tools:
                return result.final_output
            terminal_ids = {
                item.call_id for item in result.new_items
                if isinstance(item, ToolCallItem) and item.call_id and item.tool_name in terminal_tools
            }
            outputs = [item.output for item in result.new_items
                       if isinstance(item, ToolCallOutputItem) and item.call_id in terminal_ids]
            if len(outputs) != 1:
                raise llm.LLMError("模型未返回唯一的工具操作")
            return outputs[0]

    check_cancellation(cancel_check)
    runtime = llm.resolve_llm_runtime(api_key)
    try:
        try:
            return asyncio.run(invoke(runtime))
        except OpenAIError as exc:
            fallback = llm.platform_retry(runtime, exc)
            if fallback is None:
                raise
            check_cancellation(cancel_check)
            return asyncio.run(invoke(fallback))
    except (OpenAIError, AgentsException) as exc:
        raise llm.LLMError(llm.friendly_error(exc)) from None
    finally:
        check_cancellation(cancel_check)
