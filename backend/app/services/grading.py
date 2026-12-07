"""批卷：客观题规则判分，主观题调用 DeepSeek。"""
import json
import re

from app.errors import AppError
from app.models import PaperQuestion
from app.services.rag.llm import chat_json

CHOICE_TYPES = {"single", "multiple", "judge"}
SUBJECTIVE_TYPES = {"blank", "compute", "proof", "essay"}

GRADE_SYSTEM = """你是一名严谨的高等数学阅卷老师。根据题目、参考答案和评分标准，为学生答案打分。
只输出 JSON：{"score": 整数, "comment": "简短评语"}。
分数必须在 0 到满分之间，按步骤给分；答案完全正确给满分，空白给 0 分。"""

GRADE_USER = """【题目】
{stem}

【参考答案】
{answer}

【满分】
{score}

【学生答案】
{response}

请给出得分与简短评语。"""


def _correct_letters(answer: str) -> list[str]:
    return sorted(re.findall(r"[A-Z]", answer.upper()))


def _picked(choices: list[str]) -> list[str]:
    return sorted({c.upper() for c in choices if c})


def grade_objective(pq: PaperQuestion, choices: list[str]) -> tuple[int, bool]:
    correct = _correct_letters(pq.answer)
    picked = _picked(choices)
    if pq.type == "multiple":
        is_correct = bool(correct) and picked == correct
    else:
        is_correct = len(correct) == 1 and picked == correct
    return (pq.score if is_correct else 0), is_correct


def grade_subjective(pq: PaperQuestion, text: str, api_key: str | None) -> tuple[int, bool, str]:
    """Grade a written response with the reference material for its question type."""
    text = (text or "").strip()
    if not text:
        return 0, False, "空白答案"
    if not api_key:
        raise AppError(
            "DEEPSEEK_KEY_MISSING",
            "主观题批卷需要 DeepSeek API Key，请到个人中心 → API 配置中填写",
            status_code=400,
        )
    system = GRADE_SYSTEM
    reference = pq.answer
    if pq.type == "proof":
        system += "\n证明题按论证的正确性和完整性给分，接受等价证明。仅重述待证结论给 0 分。"
        if pq.analysis:
            reference = f"{reference}\n\n【参考证明】\n{pq.analysis}"
    try:
        data = chat_json(
            [
                {"role": "system", "content": system},
                {
                    "role": "user",
                    "content": GRADE_USER.format(
                        stem=pq.stem, answer=reference, score=pq.score, response=text
                    ),
                },
            ],
            api_key=api_key,
        )
        raw_score = data.get("score", None if pq.type == "proof" else 0)
        if pq.type == "proof" and (type(raw_score) is not int or not 0 <= raw_score <= pq.score):
            raise ValueError("证明题评分必须为满分范围内的整数")
        score = int(raw_score)
        score = max(0, min(pq.score, score))
        comment = str(data.get("comment", ""))[:500]
        return score, score >= pq.score, comment
    except AppError:
        raise
    except Exception as exc:
        if pq.type == "proof":
            raise AppError(
                "PROOF_GRADING_UNAVAILABLE", "证明题暂时无法评分，请稍后重新交卷", 503,
            ) from exc
        # 模型异常时按参考答案包含关系兜底，避免整份试卷提交失败
        norm = lambda s: re.sub(r"\s+", "", (s or "").lower())  # noqa: E731
        if norm(pq.answer) and norm(pq.answer) in norm(text):
            return pq.score, True, "模型不可用，按参考答案匹配给分"
        return 0, False, "模型不可用，未匹配参考答案"


def answer_needs_llm(pq: PaperQuestion, text: str) -> bool:
    return pq.type in SUBJECTIVE_TYPES and bool((text or "").strip())


def serialize_choices(choices: list[str]) -> str | None:
    return json.dumps(choices, ensure_ascii=False) if choices else None
