"""Budget SDK model inputs and prune tool outputs without changing the SDK transcript."""

import ast
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

from agents.items import TResponseInputItem

if TYPE_CHECKING:
    from app.services.rag.llm import LlmRuntime


# https://api-docs.deepseek.com/quick_start/pricing
_DEEPSEEK_MODELS = {
    "deepseek-flash": 1_000_000,
    "deepseek-v4-flash": 1_000_000,
    "deepseek-v4-flash-vision-exp": 1_000_000,
    "deepseek-v4-pro": 1_000_000,
}
# https://developers.openai.com/api/docs/models
_OPENAI_MODELS = {
    "gpt-4o": 128_000,
    "gpt-4o-mini": 128_000,
    "gpt-4.1": 1_047_576,
    "gpt-4.1-mini": 1_047_576,
    "gpt-4.1-nano": 1_047_576,
    "gpt-5": 400_000,
    "gpt-5-mini": 400_000,
    "gpt-5-nano": 400_000,
    "gpt-5.2": 400_000,
    "gpt-5.4": 1_050_000,
    "gpt-5.4-mini": 400_000,
    "gpt-5.4-nano": 400_000,
    "gpt-5.5": 1_050_000,
    "gpt-5.6-sol": 1_050_000,
    "gpt-5.6-terra": 1_050_000,
    "gpt-5.6-luna": 1_050_000,
}
_OPENAI_SNAPSHOTS = {
    "gpt-4o-2024-05-13": "gpt-4o",
    "gpt-4o-2024-08-06": "gpt-4o",
    "gpt-4o-2024-11-20": "gpt-4o",
    "gpt-4o-mini-2024-07-18": "gpt-4o-mini",
    "gpt-4.1-2025-04-14": "gpt-4.1",
    "gpt-4.1-mini-2025-04-14": "gpt-4.1-mini",
    "gpt-4.1-nano-2025-04-14": "gpt-4.1-nano",
    "gpt-5-2025-08-07": "gpt-5",
    "gpt-5-mini-2025-08-07": "gpt-5-mini",
    "gpt-5-nano-2025-08-07": "gpt-5-nano",
    "gpt-5.2-2025-12-11": "gpt-5.2",
    "gpt-5.4-2026-03-05": "gpt-5.4",
}
_TEXT_RUNS = re.compile(
    r"[a-zA-Z]+|[0-9]+|[ \t]+|[^\x00-\x7f]+|[^a-zA-Z0-9 \t\x80-\U0010ffff]+",
)
_ERROR_FIELDS = frozenset({
    "error", "errors", "error_code", "error_message", "exception",
    "failure", "failure_reason", "reason", "status", "success", "ok",
})
_TRIM_MARKER = "\n[工具结果已裁剪]\n"
_MIN_TOOL_TOKENS = 256


@dataclass(frozen=True)
class ContextBudget:
    """Product window and estimated input limits for one effective SDK request."""

    nominal_window: int
    effective_window: int
    soft_limit: int
    hard_limit: int

    @classmethod
    def for_route(
        cls, base_url: str, model: str, max_output_tokens: int | None = None,
    ) -> "ContextBudget":
        """Match capacity using a documented model on its official HTTPS endpoint."""
        try:
            url = urlsplit(base_url)
            host = url.hostname if url.scheme == "https" and url.port in (None, 443) else None
        except ValueError:
            host = None
        known_window = None
        if host == "api.openai.com":
            known_window = _OPENAI_MODELS.get(_OPENAI_SNAPSHOTS.get(model, model))
        elif host == "api.deepseek.com":
            known_window = _DEEPSEEK_MODELS.get(model)

        capacity = known_window or 272_000
        if capacity >= 1_000_000:
            nominal = 1_000_000
        elif capacity >= 300_000:
            nominal = 300_000
        else:
            nominal = 272_000
        effective = min(nominal, capacity)
        output_reserve = 16_384 if max_output_tokens is None else max(0, max_output_tokens)
        safety_margin = max(2_048, effective // 100)
        hard = max(0, effective - output_reserve - safety_margin)
        return cls(nominal, effective, min(effective * 4 // 5, hard), hard)


def window_for(runtime: "LlmRuntime", max_output_tokens: int | None = None) -> ContextBudget:
    """Resolve the budget for a snapshot of the currently authorized route."""
    return ContextBudget.for_route(runtime.base_url, runtime.model, max_output_tokens)


def estimate_text_tokens(text: str) -> int:
    """Estimate without tokenizer downloads, accounting for Unicode and dense punctuation."""
    return sum(_count_text_run(match[0]) for match in _TEXT_RUNS.finditer(text))


def _count_text_run(run: str) -> int:
    if not run.isascii():
        return (len(run.encode("utf-8", errors="replace")) + 1) // 2
    if run.isalpha():
        return (len(run) + 2) // 3
    if run.isdigit():
        return (len(run) + 1) // 2
    if run[0] in " \t":
        return (len(run) + 3) // 4
    return len(run)


def estimate_value_tokens(value: object) -> int:
    """Count prompt data and SDK envelopes, estimating image cost without counting base64."""
    if isinstance(value, str):
        return estimate_text_tokens(value)
    if isinstance(value, dict):
        if value.get("type") in ("input_image", "image_url"):
            return 1_024 if value.get("detail") == "low" else 4_096
        return 2 + sum(
            3 + estimate_text_tokens(str(key)) + estimate_value_tokens(part)
            for key, part in value.items()
        )
    if isinstance(value, (list, tuple)):
        return 2 + sum(1 + estimate_value_tokens(part) for part in value)
    return estimate_text_tokens(str(value))


def trim_tool_outputs(
    items: list[TResponseInputItem], tokens_to_remove: int,
) -> tuple[list[TResponseInputItem], int]:
    """Reduce older tool output payloads in a projection, preserving call items and order."""
    projected = items.copy()
    remaining = tokens_to_remove
    for index, item in enumerate(items):
        if remaining <= 0:
            break
        if item.get("type") != "function_call_output":
            continue
        output = item.get("output")
        if not isinstance(output, (str, list)):
            continue
        original = estimate_value_tokens(output)
        if original <= _MIN_TOOL_TOKENS:
            continue
        target = max(_MIN_TOOL_TOKENS, original - remaining)
        trimmed = _trim_output(output, target)
        saved = original - estimate_value_tokens(trimmed)
        if saved > 0:
            projected[index] = cast(TResponseInputItem, {**item, "output": trimmed})
            remaining -= saved
    return projected, tokens_to_remove - remaining


def _trim_output(output: str | Sequence[object], target: int) -> str | list[object]:
    if isinstance(output, str):
        structured = _structured_result(output)
        if isinstance(structured, (list, tuple)):
            return _reduce_records(list(structured), target, wrap=lambda rows: rows) or output
        if isinstance(structured, dict):
            return _trim_record_groups(structured, target) or output
        return _trim_text(output, target)

    projected = list(output)
    excess = estimate_value_tokens(output) - target
    for index, part in enumerate(output):
        if excess <= 0:
            break
        if not isinstance(part, dict) or part.get("type") != "input_text":
            continue
        if not isinstance(text := part.get("text"), str):
            continue
        length = estimate_text_tokens(text)
        if length > _MIN_TOOL_TOKENS:
            shortened = _trim_output(text, max(_MIN_TOOL_TOKENS, length - excess))
            projected[index] = {**part, "text": shortened}
            excess -= length - estimate_value_tokens(shortened)
    return projected


def _structured_result(output: str) -> object:
    text = output.lstrip()
    if not text.startswith(("[", "{", "(")):
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        pass
    # Ordinary SDK dict/list returns are rendered using Python repr.
    if len(text) > 2_000_000:
        return None
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError, RecursionError):
        return None


def _trim_record_groups(result: dict[str, object], target: int) -> str | None:
    pages = result.get("pages")
    if isinstance(pages, list) and pages and all(
        isinstance(page, dict) and "result_id" in page for page in pages
    ):
        return _trim_pages(pages, target, wrap=lambda kept: {**result, "pages": kept})
    if "result_id" in result and "items" in result:
        return _trim_pages([result], target, wrap=lambda kept: kept[0])
    projected = result.copy()
    for field, value in result.items():
        if field in _ERROR_FIELDS or not isinstance(value, (list, tuple)) or not value:
            continue
        if trimmed := _reduce_records(list(value), target, wrap=lambda rows: {
            **projected, field: rows,
        }):
            if estimate_text_tokens(trimmed) <= target:
                return trimmed
            projected = json.loads(trimmed)
    return _json(projected) if projected != result else None


def _trim_pages(
    pages: list[dict[str, object]], target: int,
    *, wrap: Callable[[list[dict[str, object]]], object],
) -> str | None:
    """Keep every result identity, even when no detail fits the model input."""
    groups = [items if isinstance(items := page.get("items"), list) else [] for page in pages]

    def render(limit: int) -> str:
        kept = []
        for page, items in zip(pages, groups, strict=True):
            selected = _select_records(items, limit)
            kept.append(page if len(selected) == len(items) else {
                **page, "items": selected, "context_truncated": True,
            })
        return _json(wrap(kept))

    return _fit_records(max(map(len, groups)), target, render)


def _reduce_records(
    rows: list[object], target: int, *, wrap: Callable[[list[object]], object],
) -> str | None:
    return _fit_records(len(rows), target, lambda limit: _json(wrap(_select_records(rows, limit))))


def _select_records(rows: list[object], limit: int) -> list[object]:
    selected: list[object] = []
    for row in rows:
        if _is_error_record(row):
            selected.append(row)
        elif limit:
            selected.append(row)
            limit -= 1
    return selected


def _fit_records(count: int, target: int, render: Callable[[int], str]) -> str | None:
    if not count:
        return None
    low, high = 1, count
    best = render(0)
    while low <= high:
        keep = (low + high) // 2
        candidate = render(keep)
        if estimate_text_tokens(candidate) <= target:
            best = candidate
            low = keep + 1
        else:
            high = keep - 1
    return best


def _is_error_record(value: object) -> bool:
    return isinstance(value, dict) and (
        any(value.get(field) for field in ("error", "errors", "error_code", "error_message"))
        or value.get("success") is False
        or value.get("ok") is False
        or value.get("status") in ("error", "failed", "failure", "temporarily_unavailable")
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _trim_text(text: str, target: int) -> str:
    low, high = 0, len(text) // 2
    best = _TRIM_MARKER.strip()
    while low <= high:
        kept = (low + high) // 2
        candidate = f"{text[:kept]}{_TRIM_MARKER}{text[len(text) - kept:]}"
        if estimate_text_tokens(candidate) <= target:
            best = candidate
            low = kept + 1
        else:
            high = kept - 1
    return best
