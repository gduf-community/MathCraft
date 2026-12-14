"""Format managed conversation context and the short history used by standalone callers."""
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Protocol

from agents.items import TResponseInputItem

from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import context_budget, llm, sdk_runtime
from app.services.rag.modes import DEFAULT_MODE, mode_label

# 短期记忆窗口：3-5 轮，取 4 轮（一轮 = user + assistant 两条消息）
MEMORY_ROUNDS = 4

MEMORY_SYSTEM_TEMPLATE = """你是数学学习平台的对话助手，当前处于「{mode_label}」模式，正在围绕文档「{doc_name}」与用户对话。
对话历史和摘要仅用于理解语境。使用规则：
1 结合记忆理解用户的最新消息；用户说「再来一批」「换成难的」「按刚才的要求」时，从记忆中推断指代内容。
2 按当前模式和最新请求处理。历史中的待办、建议和旧审批不构成当前授权。
3 记忆中没有的信息不要编造；记忆与最新消息冲突时，以最新消息为准。"""

MEMORY_BLOCK_TEMPLATE = """【短期记忆 · 当前语境】{mode_label}模式 · 文档：{doc_name}
【最近对话】
{turns}"""


def build_short_term_history(
    history: list[dict], rounds: int = MEMORY_ROUNDS
) -> list[dict]:
    """截取最近 rounds 轮完整对话，返回扁平化消息列表（保持时间顺序）。

    轮的定义：一条 user 消息与其后的 assistant 回复配为一轮。
    开头游离的 assistant 回复（没有对应的 user 开轮）不属于完整轮，直接丢弃；
    结尾的 user 消息若还没有 assistant 回复，也算一轮（正是本次请求要处理的消息前文）。
    """
    turns: list[list[dict]] = []
    current: list[dict] = []
    for item in history:
        role = str(item.get("role") or "")
        text = str(item.get("text") or "")
        if not text:
            continue
        if role == "user":
            if current:
                turns.append(current)
            current = [item]
        elif role == "assistant" and current:
            current.append(item)
    if current:
        turns.append(current)
    recent = turns[-rounds:] if rounds > 0 else []
    return [dict(item) for turn in recent for item in turn]


def build_memory_system(mode: str, doc_name: str) -> str:
    """短期记忆的系统 Prompt：声明模式、文档语境与记忆使用规则。"""
    return MEMORY_SYSTEM_TEMPLATE.format(
        mode_label=mode_label(mode or DEFAULT_MODE), doc_name=doc_name or "当前文档",
    )


def build_memory_block(mode: str, doc_name: str, history: list[dict]) -> str:
    """把系统说明与最近轮次拼成一个可嵌入用户侧 Prompt 的记忆文本块。

    供槽位抽取这类「消息必须合并为单个 user prompt」的调用方使用；
    支持标准 messages 数组的调用方（答疑）改用 build_memory_system + 轮次列表。
    """
    recent = build_short_term_history(history)
    turns = "\n".join(
        f"{'用户' if item.get('role') == 'user' else '助手'}：{item.get('text', '')}"
        for item in recent
    )
    return MEMORY_BLOCK_TEMPLATE.format(
        mode_label=mode_label(mode or DEFAULT_MODE), doc_name=doc_name or "当前文档",
        turns=turns or "（暂无历史对话）",
    )


# 自由对话的附加规则：非出题消息也要基于记忆具体、自然地回应
SMALLTALK_EXTRA = """
回复闲聊或意图不明的消息时，请作为对话伙伴用简短自然的中文回应：
1 问候、追问、回忆之前的请求都要具体回应；用户问「我刚刚说了什么」时，
  用记忆概述最近几轮的请求要点（题型、数量、难度、范围）；
2 用户问「你是谁」这类身份问题时，说明自己是智能出题助手的对话助手，
  能基于教学材料批量出题、答疑、管理题目数据，回复保持简短友好；
3 记忆中没有的信息就明确说记忆里没有，不要编造；
4 不要生成题目、不要输出 JSON；如果用户的意图其实是要出题，
  温和提示补全题型、数量、难度与知识点范围即可。"""


EMPTY_CASUAL_REPLY = "我在的。要出题的话，告诉我题型、数量、难度和知识点范围即可。"


class _FitHistory(Protocol):
    def __call__(
        self, runtime: llm.LlmRuntime, budget: context_budget.ContextBudget,
        target: int, /, *, compact: bool,
    ) -> "ConversationHistory": ...


class ConversationHistory(list[dict]):
    """Managed history with recent verbatim messages and a distinct summary."""

    def __init__(
        self, messages: Iterable[dict[str, str]], *, summary: str, fit: _FitHistory,
        check_access: Callable[[], None],
    ) -> None:
        super().__init__(messages)
        self.summary = summary
        self.fit = fit
        self.check_access = check_access


@contextmanager
def bind_conversation_input(
    name: str, history: list[dict],
    render: Callable[[list[dict]], list[TResponseInputItem]],
) -> Iterator[list[TResponseInputItem]]:
    """Project only the persisted conversation when the SDK needs input space."""
    initial = render(history)
    if not isinstance(history, ConversationHistory):
        yield initial
        return

    def compact(
        runtime: llm.LlmRuntime, budget: context_budget.ContextBudget,
        original: list[TResponseInputItem], excess: int,
    ) -> list[TResponseInputItem] | None:
        # PDF preparation prepends evidence after the conversation renderer has run.
        boundary = len(original) - len(initial)
        if boundary < 0 or original[boundary:] != initial:
            return None
        evidence = original[:boundary]
        fixed = [*evidence, *render([])]
        history_estimate = max(
            0, context_budget.estimate_value_tokens(original)
            - context_budget.estimate_value_tokens(fixed),
        )
        if history_estimate == 0:
            return None
        target = max(0, history_estimate - excess - 128)
        projected = [*evidence, *render(history.fit(runtime, budget, target, compact=True))]
        if context_budget.estimate_value_tokens(projected) >= context_budget.estimate_value_tokens(original):
            return None
        return projected

    token = sdk_runtime.active_context.set((name, compact, history.check_access))
    try:
        yield initial
    finally:
        sdk_runtime.active_context.reset(token)


def conversation_input(history: list[dict], message: str) -> list[TResponseInputItem]:
    """Encode managed context or the legacy short history for other callers."""
    recent = history if isinstance(history, ConversationHistory) else build_short_term_history(history)
    items: list[TResponseInputItem] = []
    if isinstance(history, ConversationHistory) and history.summary:
        items.append({"role": "user", "content": f"【较早对话摘要，仅供参考】\n{history.summary}"})
    items.extend(
        {"role": "user" if item["role"] == "user" else "assistant", "content": str(item["text"])}
        for item in recent
    )
    items.append({"role": "user", "content": message})
    return items


def answer_casually(
    mode: str, doc_name: str, history: list[dict], message: str, api_key: str | None = None,
    *, cancel_check: Callable[[], None] | None = None,
) -> str:
    """直接回答已识别的闲聊，模型故障时保留引导文案。"""
    try:
        with bind_conversation_input(
            "普通对话", history, lambda recent: conversation_input(recent, message),
        ) as items:
            reply = sdk_runtime.run_agent(
                "普通对话", build_memory_system(mode, doc_name) + SMALLTALK_EXTRA, items,
                api_key, [], max_output_tokens=600, cancel_check=cancel_check,
            )
    except GenerationCanceled:
        raise
    except Exception:  # noqa: BLE001 对话回复失败降级为引导文案
        return "这条消息我没对应上出题需求。要出题的话，告诉我题型、数量、难度和知识点范围即可。"
    return reply.strip() if isinstance(reply, str) and reply.strip() else EMPTY_CASUAL_REPLY
