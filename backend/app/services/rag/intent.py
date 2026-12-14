"""关键词先行，歧义消息由 SDK 的终止工具一次返回意图及所需的对话回复。"""
from collections.abc import Callable
from typing import Literal

from agents import function_tool
from pydantic import BaseModel

from app.services.generation_cancellation import GenerationCanceled, check_cancellation
from app.services.rag import sdk_runtime
from app.services.rag.memory import (
    EMPTY_CASUAL_REPLY, SMALLTALK_EXTRA, bind_conversation_input, build_memory_system,
    conversation_input,
)
from app.services.rag.modes import DEFAULT_MODE, MODES, product_mode

KEYWORD_HINTS: dict[str, tuple[str, ...]] = {
    "generate": (
        "出题", "出一套", "生成题", "一套题", "出一套试卷", "练习题", "习题",
        "几道题", "多少道题", "道选择题", "道判断题", "道填空题", "道计算题",
        "出些", "题量",
        "创新", "新颖", "一道高质量的题", "出一道题", "新题型", "挑战题",
        "压轴题", "趣味题", "脑洞", "创意",
    ),
    "qa": (
        "为什么", "是什么", "什么意思", "怎么理解", "如何理解", "解释一下",
        "讲解", "讲讲", "推导一下", "证明过程", "有什么区别", "区别是什么",
        "怎么求", "怎么算", "解题思路", "概念", "答疑", "我不懂",
    ),
    "data": (
        "我的收藏", "收藏的题", "收藏夹", "组卷记录", "学习空间", "我的空间",
        "学生做题", "做题情况", "完成度", "统计一下", "查询我的", "我的试卷",
        "多少份试卷", "数据分析", "删除收藏", "最有意思", "最难的一道",
    ),
}

_GREETINGS = {"你好", "您好", "你好呀", "你好啊", "嗨", "哈喽", "hello", "hi", "早上好", "晚上好"}

_ROUTING_RULES = """
根据最新消息和对话上下文调用 record_intent 一次。generate 包括取原题、改编、批量和创新命题，
包括补充上一轮的条件。qa 用于数学概念、解题讲解和推导。data 用于查询或管理账号中的收藏、
试卷、学习空间和作答数据。smalltalk 包括问候、日常交流、询问身份和回顾对话。
明确表达的需求填 high；有歧义时降低置信度，需要用户确认时设 need_confirm。拿不准时用 unknown 和 low。
出题时可在 slots 中提取已说明的题型、数量、范围和难度。smalltalk 或 unknown 时在 reply 内直接写出
给用户的中文回复，遵循以下对话规则。其他意图的 reply 留空。"""


class _GenerationSlots(BaseModel):
    """意图识别时可提取的出题条件。"""

    types: list[str] | None = None
    count: int | None = None
    scope: str | None = None
    difficulty: Literal["低", "中", "高"] | None = None


@function_tool(failure_error_function=None)
async def record_intent(
    intent: Literal["generate", "qa", "data", "smalltalk", "unknown"],
    confidence: Literal["high", "mid", "low"], reason: str, need_confirm: bool,
    reply: str, slots: _GenerationSlots | None = None,
) -> dict:
    """提交本轮分类、判断依据和需要展示的普通对话回复。"""
    casual = intent in ("smalltalk", "unknown")
    return {
        "intent": intent, "confidence": confidence, "reason": reason[:80],
        "need_confirm": intent != "smalltalk" and (need_confirm or confidence == "low"),
        "slots": slots.model_dump() if intent == "generate" and slots else {},
        "suggested_template": "none" if casual else intent,
        "reply": (reply.strip() or EMPTY_CASUAL_REPLY) if casual else "",
    }


def _decision(intent: str, reason: str, confidence: str = "high") -> dict:
    return {"intent": intent, "confidence": confidence, "reason": reason, "slots": {},
            "suggested_template": "none" if intent == "smalltalk" else intent, "need_confirm": False}


def keyword_intent(message: str, current_mode: str) -> dict | None:
    """完整问候、当前模式关键词或单一强意图可直接路由。"""
    if message.strip().rstrip("！!。.").casefold() in _GREETINGS:
        return _decision("smalltalk", "问候语")
    current = product_mode(current_mode)
    hits = {mode: [w for w in words if w in message] for mode, words in KEYWORD_HINTS.items()}
    if hits.get(current):
        return _decision(current, f"命中当前模式关键词 {'、'.join(hits[current])}")
    strong = {mode: words for mode, words in hits.items() if len(words) >= 2}
    if len(strong) == 1:
        mode, words = next(iter(strong.items()))
        return _decision(mode, f"命中 {'、'.join(words)}")
    return None


def detect_intent(
    message: str, current_mode: str, api_key: str | None = None, *,
    history: list[dict] | None = None, doc_name: str = "",
    cancel_check: Callable[[], None] | None = None,
) -> dict:
    """判定当前消息的产品意图；模型故障时保守放行已选择的模式。"""
    check_cancellation(cancel_check)
    current = product_mode(current_mode) if current_mode in MODES else DEFAULT_MODE
    decision = keyword_intent(message, current)
    if decision is not None:
        return decision
    try:
        with bind_conversation_input(
            "对话意图", history if history is not None else [],
            lambda recent: conversation_input(recent, message),
        ) as items:
            output = sdk_runtime.run_agent(
                "对话意图", build_memory_system(current, doc_name) + _ROUTING_RULES + SMALLTALK_EXTRA,
                items, api_key, [record_intent],
                terminal_tools=[record_intent.name], cancel_check=cancel_check,
            )
    except GenerationCanceled:
        raise
    except Exception:  # noqa: BLE001 意图识别失败时保留当前模式
        output = None
    if not isinstance(output, dict):
        return _decision(current, "意图不明确，按当前模式继续", "low")
    if output["intent"] == current:
        output["suggested_template"] = "none"
    return output
