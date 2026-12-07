"""Review and refill candidate questions for a single conversation turn."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace

from sqlalchemy.orm import Session

from app.models.ops_run import RunErrorCode
from app.schemas.api import ChapterDelivery, GenerationReviewGroup
from app.schemas.question import GenerateParams, OriginalShortage, Question
from app.services import chapter_generation, generation, question_review
from app.services.generation import GenerationEvents
from app.services.generation_lifecycle import error_code
from app.services.question_dedup import QuestionDeduper
from app.services.question_delivery import Progress, review_with_refill
from app.services.rag import chat_flow, question_gen
from app.services.rag.chat_attachment_context import AttachmentContext
from app.services.rag.llm import LLMError, friendly_error
from app.services.rag.question_gen import TYPE_LABELS, FailureCB
from app.services.rag.skills import ChatContext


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
) -> QuestionTurnResult:
    """Apply review and refill using the same frozen requirements and duplicate corpus."""
    deduper = QuestionDeduper(
        db, user_id, params.kb_id, existing_stems, params.existing_questions, api_key, cancel_check,
    )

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
        return question_gen.generate_questions(
            refill_params, doc_name, scope=refill_params.scope, mixed_difficulty=mixed_difficulty,
            difficulty_note=difficulty_note, existing_stems=stems, api_key=api_key,
            directive=directive, progress_cb=report, cancel_check=cancel_check,
            allow_partial=True, on_failure=on_failure, attachment_context=attachment_context,
        )

    requested = sum(item.count for item in params.types)
    questions, stats, groups = review_with_refill(
        candidates, params, requested, existing_stems, review, refill,
        progress_cb=progress, cancel_check=cancel_check, initial_events=initial_events,
        deduper=deduper, preapproved_originals=preapproved_originals,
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
    chapter_delivery: ChapterDelivery | None = None


def _prepare_chapter_turn(
    ctx: ChatContext, request: dict, check: Callable[[], None], review_progress: Progress,
) -> PreparedQuestionTurn:
    slots = dict(ctx.slot_state)
    result = PreparedQuestionTurn("", slots, False)
    try:
        plan = ctx.chapter_plan
        if plan is None:
            requirements = chapter_generation.requirements_from_request(slots, request)
            slots["chapter_requirements"] = requirements.model_dump(mode="json", exclude_none=True)
            if request.get("difficulty"):
                slots["chapter_difficulty"] = request["difficulty"]
            requirements = chapter_generation.apply_source_selection(
                requirements, request, ctx.source_mode,
            )
            slots["chapter_requirements"] = requirements.model_dump(mode="json", exclude_none=True)
            ctx.progress_cb(4, "正在定位章节并规划出题")
            plan = chapter_generation.build_plan(ctx, requirements, request, check)
            if ctx.freeze_chapter_plan is not None:
                ctx.freeze_chapter_plan(plan)
        result.params = chapter_generation.batch_params(plan)
        if ctx.on_generate is not None:
            ctx.on_generate(result.params)
        result.questions, result.chapter_delivery, result.failure_code = (
            chapter_generation.execute_plan(ctx, plan, check, review_progress)
        )
    except chapter_generation.ChapterClarification as exc:
        result.reply = str(exc)
        return result
    except LLMError as exc:
        result.reply = friendly_error(exc)
        result.failure_code = error_code(exc)
        return result
    delivered = len(result.questions)
    complete = sum(chapter.complete for chapter in result.chapter_delivery.chapters)
    chapters = len(result.chapter_delivery.chapters)
    result.reply = f"共交付 {delivered} 道题，{complete}/{chapters} 章完成。"
    if not delivered and result.failure_code == RunErrorCode.MODEL_ERROR:
        result.reply += "模型暂不可用，请重试此请求。"
    result.done = result.failure_code is None
    if result.done:
        slots.pop("chapter_requirements", None)
        slots.pop("chapter_difficulty", None)
        slots["types"] = []
    return result


def prepare_question_turn(
    ctx: ChatContext, mode: str, *, execute: Callable[[ChatContext], dict],
    cancel_check: Callable[[], None], review_progress: Progress,
    keep_slots_on_failure: bool, prior_shortage: dict | None,
) -> PreparedQuestionTurn:
    """Resolve the generation, clarification, shortage or failure before committing a turn."""
    generation_params: GenerateParams | None = None
    initial_events = GenerationEvents()
    if ctx.chapter_plan is not None:
        return _prepare_chapter_turn(ctx, {}, cancel_check, review_progress)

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
        )

    if "chapter_request" in result:
        return _prepare_chapter_turn(ctx, result["chapter_request"], cancel_check, review_progress)

    raw_failure = result.get("generation_error")
    failure_code = RunErrorCode(raw_failure) if raw_failure is not None else None
    prepared = PreparedQuestionTurn(
        result.get("reply", ""), result.get("slot_state", ctx.slot_state), result.get("done", False),
        generation_params, failure_code=failure_code, shortage=result.get("original_shortage"),
        approved_originals=result.get("approved_originals", []),
    )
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
    try:
        delivery = approve_candidates(
            ctx.db, ctx.user.id, candidates, params, doc_name=ctx.doc_name, api_key=ctx.api_key,
            existing_stems=ctx.existing_stems or [], directive=directive,
            attachment_context=result.get("generation_attachment_context", attachment_text),
            difficulty_note=str(prepared.slots.get("difficulty_note") or ""),
            mixed_difficulty=bool(prepared.slots.get("mixed_difficulty")), cancel_check=cancel_check,
            progress=ctx.progress_cb, review_progress=review_progress, initial_events=initial_events,
            preapproved_originals=(
                [Question.model_validate(item) for item in prior_shortage["approved"]]
                if prior_shortage is not None else None
            ),
        )
    except (chat_flow.NeedConfirmError, LLMError, ValueError) as exc:
        cancel_check()
        prepared.failure_code = error_code(exc)
        if isinstance(exc, chat_flow.NeedConfirmError):
            shortage = chat_flow.original_shortage_result({**prepared.slots, "scope": params.scope}, exc)
            prepared.reply = shortage["reply"]
            prepared.slots = shortage["slot_state"]
            prepared.done = False
            prepared.shortage = exc.shortage
            prepared.approved_originals = exc.approved_questions
        else:
            if keep_slots_on_failure:
                prepared.slots = ctx.slot_state
            prepared.reply = friendly_error(exc)
        return prepared

    prepared.questions = delivery.questions
    prepared.groups = delivery.groups
    prepared.reply = chat_flow.build_result_reply(
        len(delivery.questions), delivery.requested, delivery.stats, scope=params.scope or None,
        groups=delivery.groups, type_label=(TYPE_LABELS[params.types[0].type] if len(params.types) == 1
                                          else f"{len(params.types)} 类题型组合"),
    )
    if delivery.questions:
        prepared.slots["types"] = []
    return prepared
