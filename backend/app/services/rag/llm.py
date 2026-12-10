"""DeepSeek 客户端（OpenAI 兼容协议）。

凭据解析优先级：个人 API Key（用户设置）→ 平台级加密凭据（管理员配置，
Fernet 加密存库）→ 部署环境变量。前两者均可覆盖模型与接口地址。
"""
import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from threading import BoundedSemaphore, Lock
from typing import Callable, Literal, TypeVar

from httpx import TimeoutException
from openai import APIStatusError, APITimeoutError, OpenAI

from app.config import settings
from app.evaluation.question_trace import trace_stage
from app.services import latex_utils
from app.services.generation_cancellation import (
    GenerationCanceled,
    check_cancellation,
    run_checked,
)
from app.services.rag.model_logging import private_model_logs
from app.services.run_events import MetadataClient

logger = logging.getLogger(__name__)

_MODEL_CALL_WAIT_SECONDS = 0.25
_model_call_slots = BoundedSemaphore(max(1, settings.agent_model_concurrency))
_ModelResult = TypeVar("_ModelResult")


@contextmanager
def model_call_slot(cancel_check: Callable[[], None] | None = None) -> Iterator[None]:
    """持有一个进程级模型调用槽位，直到请求生命周期结束。"""
    while not _model_call_slots.acquire(timeout=_MODEL_CALL_WAIT_SECONDS):
        check_cancellation(cancel_check)
    try:
        check_cancellation(cancel_check)
        yield
    finally:
        _model_call_slots.release()


@asynccontextmanager
async def async_model_call_slot() -> AsyncIterator[None]:
    """Acquire the shared slot without blocking or parking an executor thread."""
    slots = _model_call_slots
    while not slots.acquire(blocking=False):
        await asyncio.sleep(_MODEL_CALL_WAIT_SECONDS)
    try:
        yield
    finally:
        slots.release()


def run_with_model_slot(
    operation: Callable[[], _ModelResult], cancel_check: Callable[[], None] | None = None,
) -> _ModelResult:
    """在进程级模型调用预算内运行一次同步或异步适配器调用。"""
    with model_call_slot(cancel_check):
        return operation()


class LLMError(RuntimeError):
    """模型调用失败；只有白名单中的固定提示可直接公开。"""


MISSING_KEY = "DeepSeek API Key 未配置：请到个人中心 → API 配置中填写"
CONTEXT_LIMIT = "当前模型的上下文空间不足，请缩短输入或减少附件。"
IMAGE_UNSUPPORTED = "当前模型不支持图片输入，请切换支持图片的模型，或将图片内容转为文字后重试。"
_INVALID_JSON = "模型返回的 JSON 无法解析，请重试"
_GENERIC_ERROR = "模型调用失败，请稍后重试"
_BALANCE_ERROR = "DeepSeek 账户余额不足，请到个人中心 → API 配置更换密钥或充值后重试"
_AUTH_ERROR = "DeepSeek API Key 无效，请到个人中心 → API 配置检查密钥"
_RATE_ERROR = "模型接口请求过于频繁，请等一两分钟再试"
_TIMEOUT_ERROR = "模型响应超时，请稍后重试"
_STATUS_ERRORS = {401: _AUTH_ERROR, 402: _BALANCE_ERROR, 429: _RATE_ERROR}
_SAFE_ERRORS = frozenset({
    MISSING_KEY, CONTEXT_LIMIT, IMAGE_UNSUPPORTED, _INVALID_JSON, _GENERIC_ERROR, _BALANCE_ERROR,
    _AUTH_ERROR, _RATE_ERROR, _TIMEOUT_ERROR,
})


# 思考模式的开关写法因部署而异，必须按顺序试探并记住生效的那一种。
# 自部署 vLLM（学校 newapi 走这套）只认 chat_template_kwargs，官方 DeepSeek 认 thinking.type；
# 传错时服务端要么报 400，要么静默忽略——静默忽略最坑，等于以为开了推理其实没开。
THINKING_ON_VARIANTS: tuple[dict[str, dict[str, str | bool]], ...] = (
    {"chat_template_kwargs": {"thinking": True}},   # vLLM / 自部署
    {"thinking": {"type": "enabled"}},              # DeepSeek 官方
)
THINKING_OFF_VARIANTS: tuple[dict[str, dict[str, str | bool]], ...] = (
    {"thinking": {"type": "disabled"}},             # DeepSeek 官方
    {"chat_template_kwargs": {"thinking": False}},  # vLLM / 自部署
)
# (base_url, model) -> 生效变体下标；探测一次后固定复用，避免每次调用多打一次
_thinking_variant_cache: dict[tuple[str, str], int] = {}
# 关闭思考时的探测结果：-1 表示服务端不认关闭参数，之后直接裸调
_thinking_off_cache: dict[tuple[str, str], int] = {}


def reset_thinking_probe() -> None:
    """清空开关探测缓存。改过部署地址或切换模型后需要重新探测一次。"""
    _thinking_variant_cache.clear()
    _thinking_off_cache.clear()


def _rejects_image_input(exc: Exception) -> bool:
    if not isinstance(exc, APIStatusError) or exc.status_code not in (400, 415, 422):
        return False
    return bool(re.search(
        r"\bmodel does not support (?:image(?: inputs?)?|vision)\b"
        r"|\bimage inputs? (?:is|are) not supported (?:by|for) (?:this|the) model\b"
        r"|\bimage_url is only supported by certain models\b",
        str(exc).lower(),
    ))


def friendly_error(exc: Exception) -> str:
    """仅返回固定提示，LLMError 的任意文本同样视为不可信。"""
    text = str(exc)
    if isinstance(exc, LLMError):
        for safe_message in _SAFE_ERRORS:
            if text == safe_message:
                return safe_message
    if isinstance(exc, (APITimeoutError, TimeoutException, TimeoutError)):
        return _TIMEOUT_ERROR
    if isinstance(exc, APIStatusError) and exc.status_code in _STATUS_ERRORS:
        return _STATUS_ERRORS[exc.status_code]
    if _rejects_image_input(exc):
        return IMAGE_UNSUPPORTED
    lower = text.lower()
    if "insufficient balance" in lower or "402" in text:
        return _BALANCE_ERROR
    if "invalid_api_key" in text or "401" in text:
        return _AUTH_ERROR
    if "429" in text or "rate limit" in lower or "频率" in text:
        return _RATE_ERROR
    if "timeout" in lower or "timed out" in lower:
        return _TIMEOUT_ERROR
    return _GENERIC_ERROR


_MODEL_ERROR_TRACE_CODES = {
    IMAGE_UNSUPPORTED: "model_image_unsupported",
    _TIMEOUT_ERROR: "model_timeout",
    _RATE_ERROR: "model_rate_limit",
    _GENERIC_ERROR: "model_error",
    _BALANCE_ERROR: "model_balance",
    _AUTH_ERROR: "model_auth",
}


def model_error_trace_code(safe_message: str) -> str:
    """Map an exact model error message to an allowlisted trace value."""
    return _MODEL_ERROR_TRACE_CODES.get(safe_message, "other")


_clients: dict[tuple[str, str, str], OpenAI] = {}
_platform_cache: tuple[str, str, str] | None = None
_platform_cached_at = 0.0
_PLATFORM_TTL_SECONDS = 30
_platform_lock = Lock()
_client_lock = Lock()
_platform_generation = 0


@dataclass(frozen=True)
class LlmRuntime:
    """一次调用的完整内存凭据快照；来源决定是否允许个人密钥回退。"""

    api_key: str = field(repr=False)
    base_url: str
    model: str
    source: Literal["personal", "platform", "deployment"]

    @property
    def credentials(self) -> tuple[str, str, str]:
        """供客户端缓存使用的完整三元组。"""
        return self.api_key, self.base_url, self.model


class ResolvedApiKey(str):
    """兼容旧 key 参数的内存快照；保留 str 比较与判空行为。"""

    runtime: LlmRuntime

    def __new__(cls, runtime: LlmRuntime):
        instance = super().__new__(cls, runtime.api_key)
        instance.runtime = runtime
        return instance

    def __repr__(self) -> str:
        return f"ResolvedApiKey(source={self.runtime.source!r})"


def thinking_variant(runtime: LlmRuntime | tuple[str, str, str]) -> int | None:
    """返回当前部署已探测到的开启变体下标；兼容旧版三元组。"""
    credentials = runtime.credentials if isinstance(runtime, LlmRuntime) else runtime
    return _thinking_variant_cache.get((credentials[1], credentials[2]))


def invalidate_platform_cache() -> None:
    """管理员保存模型配置后立即使平台凭据缓存失效。"""
    global _platform_cache, _platform_cached_at, _platform_generation
    with _platform_lock:
        _platform_generation += 1
        _platform_cache = None
        _platform_cached_at = 0.0


def get_platform_llm() -> tuple[str, str, str] | None:
    """读取平台级模型凭据（加密存储，管理员配置）；未配置或解密失败返回 None。"""
    global _platform_cache, _platform_cached_at
    with _platform_lock:
        now = time.monotonic()
        if _platform_cached_at and now - _platform_cached_at < _PLATFORM_TTL_SECONDS:
            return _platform_cache
        generation = _platform_generation
    try:
        from app.db import SessionLocal
        from app.models.platform_llm import PlatformLlmSetting
        from app.services.secure_store import decrypt_secret

        with SessionLocal() as db:
            row = db.get(PlatformLlmSetting, 1)
            key = decrypt_secret(row.encrypted_key) if row else None
            value = (
                key,
                row.base_url or settings.deepseek_base_url,
                row.model or settings.deepseek_model,
            ) if row and key else None
    except GenerationCanceled:
        raise
    except Exception:  # noqa: BLE001  凭据读取失败回退部署环境变量
        value = None
    with _platform_lock:
        if generation == _platform_generation:
            _platform_cache = value
            _platform_cached_at = time.monotonic()
    return value


def resolve_llm_runtime(api_key: str | None = None) -> LlmRuntime:
    """一次解析来源、密钥、地址与模型，已解析的旧接口参数不再读取平台。"""
    if isinstance(api_key, ResolvedApiKey):
        return api_key.runtime
    platform = get_platform_llm()
    if api_key:
        return LlmRuntime(
            api_key, platform[1] if platform else settings.deepseek_base_url,
            platform[2] if platform else settings.deepseek_model, "personal",
        )
    if platform:
        return LlmRuntime(*platform, source="platform")
    return LlmRuntime(
        settings.deepseek_api_key, settings.deepseek_base_url,
        settings.deepseek_model, "deployment",
    )


def resolve_runtime(api_key: str | None = None) -> tuple[str, str, str]:
    """解析本次调用的凭据，返回 (api_key, base_url, model)。"""
    return resolve_llm_runtime(api_key).credentials


def get_client(
    api_key: str | None = None, *, runtime: LlmRuntime | tuple[str, str, str] | None = None,
) -> OpenAI:
    """按完整运行凭据缓存客户端，兼容既有 api_key 调用。"""
    if isinstance(runtime, LlmRuntime):
        runtime = runtime.credentials
    api_key, base_url, model = runtime if runtime is not None else resolve_runtime(api_key)
    if not api_key:
        raise LLMError(MISSING_KEY)
    cache_key = (api_key, base_url, model)
    with _client_lock:
        cli = _clients.get(cache_key)
        if cli is None:
            cli = OpenAI(api_key=api_key, base_url=base_url,
                         timeout=float(settings.llm_timeout_seconds), max_retries=0,
                         http_client=MetadataClient(model))
            _clients[cache_key] = cli
        return cli


def _rejects_parameter(exc: Exception) -> bool:
    """只有「服务端不接受这个参数」才值得换下一种写法。

    鉴权、余额、限流、超时、网络错误换写法也没用，直接抛出去，
    否则一次 401 会被放大成两次无谓等待。
    """
    if (not isinstance(exc, APIStatusError) or exc.code == "model_not_found"
            or _rejects_image_input(exc)):
        return False
    if exc.status_code == 404:
        return exc.param in (
            "thinking", "thinking.type", "chat_template_kwargs", "chat_template_kwargs.thinking",
        )
    return exc.status_code in (400, 422)


class ThinkingProbe:
    """同步客户端和 Agents SDK 共用的思考开关探测及缓存。"""

    def __init__(self, runtime: LlmRuntime, *, enabled: bool) -> None:
        self._enabled = enabled
        self._key = (runtime.base_url, runtime.model)
        self._variants = THINKING_ON_VARIANTS if enabled else THINKING_OFF_VARIANTS
        self._cache = _thinking_variant_cache if enabled else _thinking_off_cache
        self._cached = self._cache.get(self._key)
        variants = (*range(len(self._variants)), -1)
        self.order = variants if self._cached is None else (
            self._cached, *(index for index in variants if index != self._cached),
        )

    def extra_body(self, index: int) -> dict[str, dict[str, str | bool]] | None:
        """返回当前写法，或在探测进入裸调时记录降级。"""
        if index == -1:
            if self._cached != -1:
                action = "开启" if self._enabled else "关闭"
                logger.warning("%s思考的两种参数写法均被拒绝，退回默认调用", action)
            return None
        return self._variants[index]

    def retry_after(self, index: int, exc: APIStatusError) -> bool:
        """判断是否可尝试下一种写法，并清除被拒的关闭思考缓存。"""
        if not _rejects_parameter(exc):
            return False
        if not self._enabled and index == self._cached and self._cache.get(self._key) == index:
            self._cache.pop(self._key, None)
        return index != self.order[-1]

    def accepted(self, index: int) -> None:
        """记住成功的写法；只有关闭思考才缓存裸调。"""
        if index != -1 or not self._enabled:
            self._cache[self._key] = index


def _completion_request(client: OpenAI, kwargs: dict):
    """Trace each non-streaming provider request without recording its content."""
    if kwargs.get("stream"):
        return client.chat.completions.create(**kwargs)
    with trace_stage("llm.request") as details:
        response = client.chat.completions.create(**kwargs)
        usage = getattr(response, "usage", None)
        if usage is not None:
            for name, field in (("usage_in", "prompt_tokens"), ("usage_out", "completion_tokens")):
                value = getattr(usage, field, None)
                if type(value) is int:
                    details[name] = value
        return response


def _create_with_thinking(
    client: OpenAI, kwargs: dict, runtime: LlmRuntime,
    cancel_check: Callable[[], None] | None, *, enabled: bool,
    model_slot_held: bool = False,
):
    probe = ThinkingProbe(runtime, enabled=enabled)
    for index in probe.order:
        check_cancellation(cancel_check)
        extra_body = probe.extra_body(index)
        request = {**kwargs, "extra_body": extra_body} if extra_body is not None else kwargs
        try:
            if model_slot_held:
                response = _completion_request(client, request)
            else:
                response = run_with_model_slot(
                    lambda: _completion_request(client, request), cancel_check,
                )
        except APIStatusError as exc:
            if not probe.retry_after(index, exc):
                raise
            continue
        probe.accepted(index)
        return response
    raise RuntimeError("思考参数探测未产生结果")


def _create(
    kwargs: dict, runtime: LlmRuntime, thinking_off: bool,
    cancel_check: Callable[[], None] | None = None, *, thinking: bool | None = None,
    model_slot_held: bool = False,
):
    """检查每次实际请求；显式 thinking 优先于旧版 thinking_off。"""
    check_cancellation(cancel_check)
    client = get_client(runtime=runtime)
    if thinking is not None or thinking_off:
        return _create_with_thinking(
            client, kwargs, runtime, cancel_check, enabled=thinking is True,
            model_slot_held=model_slot_held,
        )
    check_cancellation(cancel_check)
    if model_slot_held:
        return _completion_request(client, kwargs)
    return run_with_model_slot(
        lambda: _completion_request(client, kwargs), cancel_check,
    )


def platform_retry(runtime: LlmRuntime, exc: Exception) -> LlmRuntime | None:
    """个人凭据的 401/403 只允许回退到不同的平台凭据一次。"""
    if (runtime.source != "personal" or not isinstance(exc, APIStatusError)
            or exc.status_code not in (401, 403)):
        return None
    platform = get_platform_llm()
    return LlmRuntime(*platform, source="platform") if (
        platform and platform[0] != runtime.api_key
    ) else None


@private_model_logs()
def _request(
    kwargs: dict, runtime: LlmRuntime, api_key: str | None,
    thinking_off: bool, cancel_check: Callable[[], None] | None,
    *, thinking: bool | None, model_slot_held: bool = False,
):
    """保留请求参数与解析预算，仅在个人鉴权失败时切换完整平台三元组。"""
    try:
        response = _create(
            kwargs, runtime, thinking_off, cancel_check, thinking=thinking,
            model_slot_held=model_slot_held,
        )
    except GenerationCanceled:
        raise
    except Exception as exc:  # noqa: BLE001
        check_cancellation(cancel_check)
        fallback = platform_retry(runtime, exc)
        if fallback is None:
            raise
        check_cancellation(cancel_check)
        response = _create(
            {**kwargs, "model": fallback.model}, fallback, thinking_off, cancel_check,
            thinking=thinking, model_slot_held=model_slot_held,
        )
        runtime = fallback
    return response, runtime


def chat_json(
    messages: list[dict],
    api_key: str | None = None,
    retries: int = 1,
    max_tokens: int | None = None,
    thinking_off: bool = False,
    cancel_check: Callable[[], None] | None = None,
    *, thinking: bool | None = None, temperature: float = 0.7, budget_escalations: int = 2,
) -> dict:
    """请求 JSON；仅解析错误重试，保留取消参数位置与思考模式关键字约定。"""
    msgs = list(messages)
    budget = max_tokens
    left = retries
    escalations = 0
    try:
        runtime = run_checked(cancel_check, resolve_llm_runtime, api_key)
        while True:
            check_cancellation(cancel_check)
            kwargs: dict = {
                "model": runtime.model, "messages": msgs,
                "response_format": {"type": "json_object"}, "temperature": temperature,
            }
            if budget:
                kwargs["max_tokens"] = budget
            resp, runtime = run_checked(
                cancel_check, _request, kwargs, runtime, api_key, thinking_off, cancel_check,
                thinking=thinking,
            )
            content = resp.choices[0].message.content or ""
            try:
                data = json.loads(latex_utils.escape_bare_commands_in_json(content))
                if not isinstance(data, dict):
                    raise json.JSONDecodeError("顶层必须是 JSON 对象", content, 0)
                return data
            except json.JSONDecodeError as exc:
                check_cancellation(cancel_check)
                temperature = 0.3
                if budget and escalations < budget_escalations:
                    escalations += 1
                    budget = int(budget * 1.6)
                    continue
                if left > 0:
                    left -= 1
                    msgs = msgs + [
                        {"role": "assistant", "content": content},
                        {"role": "user", "content": (
                            f"上面的输出无法解析为 JSON（错误：{exc}）。请严格只输出合法 JSON。"
                        )},
                    ]
                    continue
                raise LLMError(_INVALID_JSON) from None
    except GenerationCanceled:
        raise
    except Exception as exc:  # noqa: BLE001
        check_cancellation(cancel_check)
        raise LLMError(friendly_error(exc)) from None


def chat_text(
    messages: list[dict],
    api_key: str | None = None,
    temperature: float = 0.7,
    max_tokens: int | None = None,
    thinking_off: bool = False,
    response_format: dict | None = None,
    cancel_check: Callable[[], None] | None = None,
    *, thinking: bool | None = None,
) -> str:
    """返回文本，保持参数、取消传播与固定安全错误。"""
    try:
        runtime = run_checked(cancel_check, resolve_llm_runtime, api_key)
        kwargs: dict = {
            "model": runtime.model, "messages": messages, "temperature": temperature,
        }
        if max_tokens:
            kwargs["max_tokens"] = max_tokens
        if response_format:
            kwargs["response_format"] = response_format
        resp, _ = run_checked(
            cancel_check, _request, kwargs, runtime, api_key, thinking_off, cancel_check,
            thinking=thinking,
        )
        return resp.choices[0].message.content or ""
    except GenerationCanceled:
        raise
    except Exception as exc:  # noqa: BLE001
        check_cancellation(cancel_check)
        raise LLMError(friendly_error(exc)) from None


def chat_stream(
    messages: list[dict],
    api_key: str | None = None,
    max_tokens: int | None = None,
    thinking_off: bool = False,
    temperature: float = 0.7,
    cancel_check: Callable[[], None] | None = None,
    *, thinking: bool | None = None,
) -> Iterator[str]:
    """流式交付增量；等待已发起的流退出并关闭后再传播取消。"""
    try:
        runtime = run_checked(cancel_check, resolve_llm_runtime, api_key)
        kwargs: dict = {
            "model": runtime.model, "messages": messages, "temperature": temperature, "stream": True,
        }
        if max_tokens:
            kwargs["max_tokens"] = max_tokens
        with model_call_slot(cancel_check):
            resp, _ = _request(
                kwargs, runtime, api_key, thinking_off, cancel_check, thinking=thinking,
                model_slot_held=True,
            )
            try:
                chunks = iter(resp)
                while True:
                    with private_model_logs():
                        chunk = next(chunks, None)
                    if chunk is None:
                        break
                    choice = chunk.choices[0] if getattr(chunk, "choices", None) else None
                    delta = getattr(choice, "delta", None) if choice else None
                    piece = getattr(delta, "content", None) if delta else None
                    if piece:
                        yield piece
            finally:
                with private_model_logs():
                    resp.close()
        check_cancellation(cancel_check)
    except GenerationCanceled:
        raise
    except Exception as exc:  # noqa: BLE001
        check_cancellation(cancel_check)
        raise LLMError(friendly_error(exc)) from None
