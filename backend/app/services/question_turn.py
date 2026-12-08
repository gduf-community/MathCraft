"""Review and refill candidate questions for a single conversation turn."""

import json
from hashlib import sha256
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from agents import function_tool
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from app.models.ops_run import RunErrorCode
from app.schemas.api import DeliveryStatus, GenerationReviewGroup
from app.schemas.question import GenerateParams, OriginalShortage, Question
from app.services import generation, question_review
from app.services.generation import GenerationEvents
from app.services.generation_lifecycle import error_code
from app.services.question_dedup import QuestionDeduper
from app.services.question_delivery import Progress, matches_reviewed_original, review_with_refill
from app.services.rag import chat_flow, material_retrieval, question_gen, retrieval, sdk_tools
from app.services.rag.chat_attachment_context import SCOPE_ATTACHMENT_REFERENCES, AttachmentContext
from app.services.rag.llm import LLMError, friendly_error
from app.services.rag.original_source import SourceExercise
from app.services.rag.question_gen import TYPE_LABELS, FailureCB, QuestionWithParent
from app.services.rag.skills import ChatContext
from app.services.rag.slots import PENDING_QUESTION_BATCH


class PendingCandidate(BaseModel):
    """Reviewed content with the parent evidence needed if requirements change."""

    question: Question
    parent: SourceExercise | None = None

    def restore(self, params: GenerateParams, *, same_attachment_material: bool) -> Question | None:
        """Restore a candidate only when its recorded source can still be verified."""
        question = self.question
        if question.source_mode is None:
            return None
        provenance = question.provenance
        if self.parent is not None and self.parent.item.provenance != provenance:
            return None
        if provenance is not None:
            if (params.original_version is None or not provenance.chunk_ids
                    or not question_gen.is_pinned_original(provenance, params)):
                return None
        elif self.parent is not None:
            if not same_attachment_material:
                return None
        elif question.classification == "variant":
            return None
        if question.classification == "original" and not matches_reviewed_original(question, params):
            return None
        return QuestionWithParent.from_parent(question, self.parent) if self.parent else question


class PendingQuestionBatch(BaseModel):
    """Session-owned approvals bound to the exact reviewed task conditions."""

    signature: str
    attachment_fingerprint: str | None = None
    candidates: list[PendingCandidate]


def _task_signature(
    ctx: ChatContext, params: GenerateParams, slots: dict, directive: str, material: str,
) -> str:
    task = params.model_dump(mode="json")
    task["existing_questions"] = [q.model_dump(mode="json") for q in params.existing_questions]
    payload = {
        "user": ctx.user.id, "session": ctx.session.id, "task": task,
        "difficulty_note": slots.get("difficulty_note"),
        "mixed_difficulty": slots.get("mixed_difficulty"), "directive": directive,
        "material": material,
    }
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class QuestionTurnResult:
    """The approved questions and quota results to publish together."""

    questions: list[Question]
    stats: question_review.ReviewStats
    groups: list[GenerationReviewGroup]
    requested: int


def approve_candidates(
    db: Session, user_id: str, candidates: list[Question], params: GenerateParams, *,
    doc_name: str, api_key: str | None, existing_stems: list[str], directive: str,
    attachment_context: str, difficulty_note: str, mixed_difficulty: bool,
    cancel_check: Callable[[], None], progress: Progress, review_progress: Progress,
    initial_events: GenerationEvents, preapproved_originals: list[Question] | None = None,
    preapproved_questions: list[Question] | None = None,
    ctx: ChatContext,
) -> QuestionTurnResult:
    """Apply review and refill using the same frozen requirements and duplicate corpus."""
    deduper = QuestionDeduper(
        db, user_id, params.kb_id, existing_stems, params.existing_questions, api_key, cancel_check,
    )

    seen: dict[str, dict] = {}
    selected: list[dict] = []
    pinned = material_retrieval.MaterialScope(
        params.kb_id, params.doc_id, params.original_version, params.simplified_version,
    )

    def remember(hit: dict, _text: str) -> None:
        identifier = hit.get("chunk_id")
        if (isinstance(identifier, str) and hit.get("source") == "original"
                and hit.get("document_id") == pinned.document_id
                and (hit.get("source_version") or "legacy") == pinned.original_version):
            seen[identifier] = hit

    @function_tool(failure_error_function=None)
    def select_generation_material(chunk_ids: list[str]) -> dict:
        """选择本轮 search_material 读过的教材原文块作为后续命题材料，空列表恢复默认取材。"""
        cancel_check()
        if len(chunk_ids) > 8 or any(key not in seen for key in chunk_ids):
            return {"error": "只能选择本轮读过的至多八个教材原文块。"}
        selected[:] = retrieval.annotate_source_boundaries(
            [seen[key] for key in dict.fromkeys(chunk_ids)], pinned.bank_id,
            source_version=pinned.original_version,
        )
        cancel_check()
        return {"selected": list(dict.fromkeys(chunk_ids))}

    material_ctx = replace(ctx, attachment_context=attachment_context)
    tools = [*sdk_tools.material_tools(material_ctx, remember, pinned, include_chunk_ids=True),
             select_generation_material]

    def review(
        pool: list[Question], review_params: GenerateParams, _stems: list[str],
    ) -> tuple[list[Question], question_review.ReviewStats]:
        cancel_check()
        return question_review.review_questions(
            db, user_id, pool, review_params, doc_name, api_key, None,
            progress=review_progress, cancel_check=cancel_check, deduplicate=False,
        )

    def refill(
        refill_params: GenerateParams, stems: list[str], report: Progress, on_failure: FailureCB,
    ) -> list[Question]:
        def selected_blocks(_query: str) -> list[dict]:
            cancel_check()
            return list(selected)

        return question_gen.generate_questions(
            refill_params, doc_name, scope=refill_params.scope, mixed_difficulty=mixed_difficulty,
            difficulty_note=difficulty_note, existing_stems=stems, api_key=api_key,
            directive=directive, progress_cb=report, cancel_check=cancel_check,
            allow_partial=True, on_failure=on_failure,
            retrieve_fn=selected_blocks if selected else None,
            attachment_context=attachment_context,
        )

    requested = sum(item.count for item in params.types)
    questions, stats, groups = review_with_refill(
        candidates, params, requested, existing_stems, review, refill,
        progress_cb=progress, cancel_check=cancel_check, initial_events=initial_events,
        deduper=deduper, preapproved_originals=preapproved_originals,
        preapproved_questions=preapproved_questions,
        api_key=api_key, material_tools=tools,
    )
    return QuestionTurnResult(questions, stats, groups, requested)


@dataclass(slots=True)
class PreparedQuestionTurn:
    """A conversation generation result ready for the route's shared transaction."""

    reply: str
    slots: dict[str, object]
    done: bool
    params: GenerateParams | None = None
    questions: list[Question] = field(default_factory=list)
    groups: list[GenerationReviewGroup] = field(default_factory=list)
    failure_code: RunErrorCode | None = None
    shortage: OriginalShortage | None = None
    approved_originals: list[Question] = field(default_factory=list)
    delivery_status: DeliveryStatus = "waiting_input"
    delivery_reason: str | None = "requirements_incomplete"


def legacy_question_turn(
    slots: dict, frozen_plan: dict[str, object] | None = None,
) -> PreparedQuestionTurn | None:
    """Retire pending chapter execution while preserving the user's old requirements."""
    requirements = slots.get("chapter_requirements")
    if requirements is None and frozen_plan is None:
        return None
    prior = {"requirements": requirements, "difficulty": slots.get("chapter_difficulty")}
    if frozen_plan is not None:
        prior["frozen_plan"] = frozen_plan
    return PreparedQuestionTurn(
        "旧按章任务已停止续跑，历史消息、题目和报告仍可查看。"
        "请重新发送原出题要求，确认总题量、题型、范围和来源约束；不会自动改写每章配额。"
        "\n旧要求供核对：" + json.dumps(prior, ensure_ascii=False),
        {}, False, delivery_reason="legacy_request_resubmission",
    )


def prepare_question_turn(
    ctx: ChatContext, mode: str, *, execute: Callable[[ChatContext], dict],
    cancel_check: Callable[[], None], review_progress: Progress,
    keep_slots_on_failure: bool, prior_shortage: dict | None,
) -> PreparedQuestionTurn:
    """Resolve the generation, clarification, shortage or failure before committing a turn."""
    generation_params: GenerateParams | None = None
    initial_events = GenerationEvents()
    legacy = legacy_question_turn(ctx.slot_state)
    if legacy is not None:
        return legacy

    def begin(params: GenerateParams) -> None:
        nonlocal generation_params
        generation_params = params
        if ctx.on_generate is not None:
            ctx.on_generate(params)

    try:
        result = execute(replace(
            ctx, on_generate=begin, on_generation_failure=initial_events.record,
        ))
    except chat_flow.NeedConfirmError as exc:
        result = chat_flow.original_shortage_result(ctx.slot_state, exc)
    except LLMError as exc:
        return PreparedQuestionTurn(
            friendly_error(exc), ctx.slot_state, False, generation_params,
            failure_code=error_code(exc),
            delivery_status="failed", delivery_reason=error_code(exc).value,
        )

    raw_failure = result.get("generation_error")
    failure_code = RunErrorCode(raw_failure) if raw_failure is not None else None
    prepared = PreparedQuestionTurn(
        result.get("reply", ""), result.get("slot_state", ctx.slot_state), result.get("done", False),
        generation_params, failure_code=failure_code, shortage=result.get("original_shortage"),
        approved_originals=result.get("approved_originals", []),
    )
    if failure_code is not None:
        prepared.delivery_status = (
            "waiting_input" if failure_code == RunErrorCode.NEED_CONFIRM else "failed"
        )
        prepared.delivery_reason = failure_code.value
    if not result.get("questions") and (generation_params is None or failure_code is not None):
        return prepared

    candidates = [Question.model_validate(item) for item in result["questions"]]
    params = generation_params or generation.build_params_from_slots(
        prepared.slots, ctx.session.bank_id, ctx.session.document_id,
    ).model_copy(update={"existing_questions": ctx.existing_questions})
    prepared.params = params
    directive = result.get("generation_directive")
    if directive is None:
        directive = chat_flow.creative_directive(params, prepared.slots)
    attachment_text = (
        ctx.attachment_context.text if isinstance(ctx.attachment_context, AttachmentContext)
        else ctx.attachment_context
    )
    generation_material = result.get("generation_attachment_context", attachment_text)
    signature = _task_signature(ctx, params, prepared.slots, directive, generation_material)
    attachment_fingerprint = None
    if generation_material:
        material = json.dumps([params.scope, generation_material], ensure_ascii=False)
        attachment_fingerprint = sha256(material.encode()).hexdigest()
    pending = None
    if raw_pending := ctx.slot_state.get(PENDING_QUESTION_BATCH):
        try:
            pending = PendingQuestionBatch.model_validate(raw_pending)
        except ValidationError:
            prepared.slots.pop(PENDING_QUESTION_BATCH, None)
    approved = []
    if pending is not None:
        same_material = (
            attachment_fingerprint is not None
            and pending.attachment_fingerprint == attachment_fingerprint
        )
        previous = []
        retained = []
        for candidate in pending.candidates:
            question = candidate.restore(params, same_attachment_material=same_material)
            if question is not None:
                previous.append(question)
                retained.append(candidate)
        if len(retained) != len(pending.candidates):
            if retained:
                pending.candidates = retained
                prepared.slots[PENDING_QUESTION_BATCH] = pending.model_dump(mode="json")
            else:
                prepared.slots.pop(PENDING_QUESTION_BATCH, None)
        if pending.signature == signature:
            approved = previous
        else:
            candidates = [*previous, *candidates]
    try:
        delivery = approve_candidates(
            ctx.db, ctx.user.id, candidates, params, doc_name=ctx.doc_name, api_key=ctx.api_key,
            existing_stems=ctx.existing_stems or [], directive=directive,
            attachment_context=generation_material,
            difficulty_note=str(prepared.slots.get("difficulty_note") or ""),
            mixed_difficulty=bool(prepared.slots.get("mixed_difficulty")), cancel_check=cancel_check,
            progress=ctx.progress_cb, review_progress=review_progress, initial_events=initial_events,
            preapproved_originals=(
                [Question.model_validate(item) for item in prior_shortage["approved"]]
                if prior_shortage is not None else None
            ),
            preapproved_questions=approved,
            ctx=ctx,
        )
    except chat_flow.ParentRequired as exc:
        cancel_check()
        prepared.reply = str(exc)
        prepared.slots = {**prepared.slots, "parent_confirmation_pending": True}
        prepared.done = False
        prepared.failure_code = RunErrorCode.NEED_CONFIRM
        prepared.delivery_reason = "parent_material_required"
        return prepared
    except (chat_flow.NeedConfirmError, LLMError, ValueError) as exc:
        cancel_check()
        prepared.failure_code = error_code(exc)
        prepared.done = False
        prepared.delivery_status = (
            "waiting_input" if isinstance(exc, chat_flow.NeedConfirmError) else "failed"
        )
        prepared.delivery_reason = prepared.failure_code.value
        if isinstance(exc, chat_flow.NeedConfirmError):
            shortage = chat_flow.original_shortage_result({**prepared.slots, "scope": params.scope}, exc)
            prepared.reply = shortage["reply"]
            prepared.slots = shortage["slot_state"]
            prepared.done = False
            prepared.shortage = exc.shortage
            prepared.approved_originals = exc.approved_questions
        else:
            if keep_slots_on_failure:
                prior_slots = dict(ctx.slot_state)
                prior_slots.pop(PENDING_QUESTION_BATCH, None)
                if PENDING_QUESTION_BATCH in prepared.slots:
                    prior_slots[PENDING_QUESTION_BATCH] = prepared.slots[PENDING_QUESTION_BATCH]
                prepared.slots = prior_slots
            prepared.reply = friendly_error(exc)
        return prepared

    prepared.questions = delivery.questions
    prepared.groups = delivery.groups
    status = delivery.stats.delivery_status
    prepared.delivery_status = status
    prepared.delivery_reason = delivery.stats.delivery_reason or {
        "complete": "requirements_satisfied", "partial": "quota_shortfall",
        "waiting_input": "clarification_required", "budget_exhausted": "turn_budget_exhausted",
    }[status]
    prepared.done = status in ("complete", "partial")
    if status == "waiting_input":
        prepared.reply = delivery.stats.clarification or "请补充出题要求后继续。"
        prepared.slots[PENDING_QUESTION_BATCH] = PendingQuestionBatch(
            signature=signature, attachment_fingerprint=attachment_fingerprint,
            candidates=[PendingCandidate(
                question=q, parent=q.parent if isinstance(q, QuestionWithParent) else None,
            ) for q in delivery.questions],
        ).model_dump(mode="json")
        prepared.questions = []
        return prepared
    if status == "budget_exhausted":
        prepared.reply = "本轮出题预算已用尽，尚未完成要求。请调整要求后重试。"
        prepared.failure_code = RunErrorCode.GENERATION_ERROR
        prepared.questions = []
        return prepared
    prepared.reply = chat_flow.build_result_reply(
        len(delivery.questions), delivery.requested, delivery.stats, scope=params.scope or None,
        groups=delivery.groups, type_label=(TYPE_LABELS[params.types[0].type] if len(params.types) == 1
                                          else f"{len(params.types)} 类题型组合"),
    )
    prepared.slots.pop(PENDING_QUESTION_BATCH, None)
    if delivery.questions:
        prepared.slots["types"] = []
        for key in (SCOPE_ATTACHMENT_REFERENCES, "image_exercise", "image_note", "screenshot_scope"):
            prepared.slots.pop(key, None)
    return prepared
