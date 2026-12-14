"""Review and refill candidate questions for a single conversation turn."""

import json
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from threading import RLock
from collections.abc import Callable
from dataclasses import dataclass, field, replace

from agents import function_tool
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from app.models.ops_run import RunErrorCode
from app.models.question import GenerationBatch, Question as SavedQuestion
from app.schemas.api import (
    ChapterDelivery, ChapterDeliveryItem, DeliveryStatus, GenerationReviewGroup,
)
from app.schemas.question import (
    ChapterReference, ChapterSourceRequirement, GenerateParams, OriginalShortage, Question,
    QuestionRequirements,
)
from app.evaluation.question_trace import trace_stage
from app.services import generation, question_planning, question_review
from app.services.generation import GenerationEvents
from app.services.generation_lifecycle import error_code
from app.services.question_dedup import QuestionDeduper
from app.services.question_delivery import Progress, matches_reviewed_original, review_with_refill
from app.services.rag import (
    chapter_material, chat_flow, material_retrieval, question_gen, retrieval, sdk_tools,
)
from app.services.rag.attachment_generation import attachment_only
from app.services.rag.chat_attachment_context import SCOPE_ATTACHMENT_REFERENCES, AttachmentContext
from app.services.rag.llm import LLMError, friendly_error, observe_failure
from app.services.rag.original_source import SourceExercise, original_candidate_id
from app.services.rag.question_gen import TYPE_LABELS, FailureCB, QuestionWithParent
from app.services.rag.skills import ChatContext
from app.services.rag.slots import PENDING_QUESTION_BATCH
from app.services.rag_runtime import RuntimeSnapshot, use_snapshot

QUESTION_PROGRESS = "question_progress"


@dataclass(frozen=True)
class _ChapterEvidence:
    """One pinned, cropped chapter snapshot shared by restoration, generation and review."""

    materials: dict[str, chapter_material.ChapterMaterial]
    _rankings: dict[
        tuple[material_retrieval.MaterialScope, str, str, frozenset[str], str, RuntimeSnapshot],
        tuple[str, ...],
    ] = field(default_factory=dict, init=False, repr=False, compare=False)

    @classmethod
    def load(cls, params: GenerateParams, check: Callable[[], None]) -> "_ChapterEvidence":
        if attachment_only(params):
            return cls({})
        plan = params.question_plan
        chapters = ([item.target_chapter for item in plan.allocations] if plan else [])
        if params.target_chapter is not None:
            chapters.append(params.target_chapter)
        if not any(chapters):
            return cls({})
        if plan is not None and (
            plan.original_version != params.original_version
            or plan.simplified_version != params.simplified_version
        ):
            raise ValueError("章节计划与执行材料版本不一致")
        pinned = material_retrieval.MaterialScope(
            params.kb_id, params.doc_id, params.original_version, params.simplified_version,
        )
        catalog, materials = (
            chapter_material.load_snapshot(pinned, check, temporary_chapters=plan.temporary_chapters)
            if plan is not None and plan.temporary_chapters
            else chapter_material.load_snapshot(pinned, check)
        )
        if (plan is not None and plan.requirements.all_chapters
                and not catalog.whole_book_supported and not plan.unresolved_scope):
            raise ValueError(catalog.reason or "无法核验整书章节范围")
        evidence = cls(materials)
        for chapter in chapters:
            if chapter is not None:
                evidence.for_params(params.model_copy(update={"target_chapter": chapter}))
        return evidence

    def for_params(self, params: GenerateParams) -> chapter_material.ChapterMaterial:
        chapter = params.target_chapter
        material = self.materials.get(chapter.id) if chapter is not None else None
        if (material is None or chapter is None or material.chapter.title != chapter.title
                or material.document_id != params.doc_id
                or material.original_version != params.original_version
                or material.simplified_version != params.simplified_version
                or not material.original_blocks):
            raise ValueError("目标章节未知、材料为空或版本不匹配")
        return material

    def exercise_blocks(self, params: GenerateParams) -> tuple[list[dict], bool]:
        material = self.for_params(params)
        return [*material.original_blocks, *material.simplified_blocks], False

    def retrieve(
        self, params: GenerateParams, query: str, check: Callable[[], None],
        selected_ids: set[str],
    ) -> list[dict]:
        check()
        material = self.for_params(params)
        source = "simplified" if material.simplified_blocks and not selected_ids else "original"
        blocks = material.simplified_blocks if source == "simplified" else material.original_blocks
        if selected_ids:
            blocks = [block for block in blocks if block["chunk_id"] in selected_ids]
        by_id = {block["chunk_id"]: block for block in blocks if block["chapter_indexable"]}
        version = material.simplified_version if source == "simplified" else material.original_version
        pending_key = None
        ranked: tuple[str, ...] = ()
        if by_id:
            with use_snapshot() as snapshot:
                scope = material_retrieval.MaterialScope(
                    params.kb_id, material.document_id,
                    material.original_version, material.simplified_version,
                )
                key = (scope, material.chapter.id, source, frozenset(selected_ids),
                       query, snapshot)
                cached = self._rankings.get(key)
                if cached is not None:
                    ranked = cached
                else:
                    result = retrieval.hybrid_retrieve(
                        params.kb_id, query, document_id=params.doc_id, source=source,
                        version=version, chunk_ids=tuple(by_id), cancel_check=check,
                    )
                    ranked = tuple(hit["chunk_id"] for hit in result["reranked"]
                                   if hit["chunk_id"] in by_id)
                    if (version and ranked and not result["recall_incomplete"]
                            and result["rerank_outcome"] == "applied"):
                        pending_key = key
        check()
        visible = retrieval.visible_chunk_ids(
            params.kb_id, params.doc_id, {block["chunk_id"] for block in blocks},
            source=source, version=version,
        )
        hits = [by_id[cid] for cid in ranked]
        cropped = [block for block in blocks if not block["chapter_indexable"]]
        remaining = [block for cid, block in by_id.items() if cid not in ranked]
        output = [block for block in cropped + hits + remaining if block["chunk_id"] in visible][:8]
        check()
        if pending_key is not None and visible.issuperset(ranked):
            self._rankings[pending_key] = ranked
        return deepcopy(output)


class PendingCandidate(BaseModel):
    """Reviewed content with the parent evidence needed if requirements change."""

    question: Question
    parent: SourceExercise | None = None
    reviewed_original_id: str | None = None

    def restore(
        self, params: GenerateParams, *, same_attachment_material: bool,
        chapter_original_blocks_fn: question_gen.ChapterOriginalBlocksFn | None = None,
        attachment_context: str = "",
    ) -> Question | None:
        """Restore a candidate only when its recorded source can still be verified."""
        question = self.question
        if question.source_mode is None:
            return None
        if params.require_parent and question.source_mode == "new" and self.parent is None:
            return None
        provenance = question.provenance
        if self.parent is not None and self.parent.item.provenance != provenance:
            return None
        if attachment_only(params):
            if not same_attachment_material:
                return None
        elif provenance is not None:
            original = params.original_version and question_gen.is_pinned_original(provenance, params)
            summary = self.parent is not None and question_gen.is_pinned_summary(provenance, params)
            if not provenance.chunk_ids or not (original or summary):
                return None
        elif self.parent is not None:
            if not same_attachment_material:
                return None
        elif question.classification == "variant":
            return None
        if question.classification == "original" and not matches_reviewed_original(
            question, params, attachment_context=attachment_context,
        ):
            return None
        if not question_gen.chapter_evidence_matches(
            question, params, chapter_original_blocks_fn, parent=self.parent,
            attachment_context=attachment_context,
        ):
            return None
        return QuestionWithParent.from_parent(question, self.parent) if self.parent else question


class PendingQuestionBatch(BaseModel):
    """Session-owned approvals bound to the exact reviewed task conditions."""

    signature: str
    content_signature: str | None = None
    attachment_fingerprint: str | None = None
    candidates: list[PendingCandidate]


class QuestionProgress(BaseModel):
    """Server execution checkpoints, never part of the user requirement plan."""

    task_signature: str = ""
    content_signature: str = ""
    attachment_fingerprint: str | None = None
    active: bool = True
    bank_id: str = ""
    published_question_ids: list[str] = Field(default_factory=list)
    published_questions: list[PendingCandidate] = Field(default_factory=list)


def record_published_questions(slots: dict, questions: list[Question]) -> None:
    """Add publication references to the same transaction that persists the delivered batch."""
    progress = QuestionProgress.model_validate(slots.get(QUESTION_PROGRESS) or {})
    known = set(progress.published_question_ids)
    for question in questions:
        if question.id in known:
            continue
        known.add(question.id)
        progress.published_question_ids.append(question.id)
        progress.published_questions.append(PendingCandidate(
            question=question,
            parent=question.parent if isinstance(question, QuestionWithParent) else None,
            reviewed_original_id=(original_candidate_id(
                progress.bank_id, question.knowledgePoint, question.type,
                question.stem, question.options, question.provenance,
            ) if question.classification == "original" and question.provenance else None),
        ))
    slots[QUESTION_PROGRESS] = progress.model_dump(mode="json")


def load_published_questions(
    db: Session, user_id: str, params: GenerateParams, progress: QuestionProgress, *,
    same_attachment_material: bool,
    chapter_original_blocks_fn: question_gen.ChapterOriginalBlocksFn | None = None,
    attachment_context: str = "",
) -> list[Question]:
    """Count only existing, owned publications whose reviewed content is still unchanged."""
    binding = (None, None) if attachment_only(params) else (params.kb_id, params.doc_id)
    published = []
    known = set(progress.published_question_ids)
    for reference in progress.published_questions:
        if reference.question.id not in known:
            continue
        row = db.get(SavedQuestion, reference.question.id, populate_existing=True)
        if (row is None or row.created_by != user_id or (row.bank_id, row.document_id) != binding):
            continue
        batch = db.get(GenerationBatch, row.batch_id, populate_existing=True)
        if (batch is None or batch.user_id != user_id or (batch.bank_id, batch.document_id) != binding):
            continue
        try:
            actual_data = {**reference.question.model_dump(), **{
                "type": row.type, "score": row.score, "difficulty": row.difficulty,
                "stem": row.stem, "options": json.loads(row.options_json or "[]"),
                "answer": row.answer, "analysis": row.analysis,
                "knowledgePoint": row.knowledge_point or "", "source_mode": row.source_mode,
                "classification": row.classification,
                "provenance": json.loads(row.provenance_json) if row.provenance_json else None,
                "target_chapter": (json.loads(row.target_chapter_json)
                                   if row.target_chapter_json else None),
            }}
            actual = Question.model_validate(actual_data)
        except (ValueError, TypeError):
            continue
        if actual != reference.question:
            continue
        candidate_params = _candidate_params(actual, params)
        if candidate_params is None:
            continue
        published_id = actual.id
        if actual.classification == "original" and actual.provenance:
            source_id = original_candidate_id(
                params.kb_id, actual.knowledgePoint, actual.type,
                actual.stem, actual.options, actual.provenance,
            )
            if reference.reviewed_original_id not in (None, source_id):
                continue
            actual = actual.model_copy(update={"id": source_id})
        restored = reference.model_copy(update={"question": actual}).restore(
            candidate_params, same_attachment_material=same_attachment_material,
            chapter_original_blocks_fn=chapter_original_blocks_fn, attachment_context=attachment_context,
        )
        if restored is not None:
            restored.id = published_id
            published.append(restored)
            known.remove(published_id)
    return published


def _attachment_identity(ctx: ChatContext, slots: dict, material: str) -> list[dict]:
    if not material:
        return []
    reads = []
    if isinstance(ctx.attachment_context, AttachmentContext):
        reads.extend(read.model_dump(exclude={"preview"}) for read in (
            *ctx.attachment_context.fresh_reads, *ctx.attachment_context.carried_reads,
        ))
    saved = slots.get(SCOPE_ATTACHMENT_REFERENCES)
    if not reads and isinstance(saved, list):
        reads.extend(item for item in saved if isinstance(item, dict))
    unique = {json.dumps(read, sort_keys=True, ensure_ascii=False): read for read in reads}
    return [unique[key] for key in sorted(unique)]


def _task_signature(
    ctx: ChatContext, params: GenerateParams, slots: dict, directive: str, material: str,
) -> str:
    task = params.model_dump(mode="json")
    if not params.require_parent:
        task.pop("require_parent")
    if params.question_plan is not None and not params.question_plan.requirements.require_parent:
        task["question_plan"]["requirements"].pop("require_parent")
    task["existing_questions"] = [q.model_dump(mode="json") for q in params.existing_questions]
    payload = {
        "user": ctx.user.id, "session": ctx.session.id, "task": task,
        "difficulty_note": slots.get("difficulty_note"),
        "mixed_difficulty": slots.get("mixed_difficulty"), "directive": directive,
        "material": material,
        "attachment_reads": _attachment_identity(ctx, slots, material),
    }
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _content_signature(
    ctx: ChatContext, params: GenerateParams, slots: dict, directive: str, material: str,
) -> str:
    """Ignore quota allocation changes while retaining every content and evidence requirement."""
    task = params.model_dump(mode="json", exclude={
        "types", "existing_stems", "existing_questions", "question_plan",
        "original_shortage_choice",
    })
    if not params.require_parent:
        task.pop("require_parent")
    if params.question_plan is not None:
        for key in ("difficulty", "source_mode", "allowed_sources"):
            task.pop(key, None)
        # Canonical requirements carry directives; the default source is only an allocation detail.
        directive = ""
        task["image_note"] = slots.get("image_note")
        requirements = params.question_plan.requirements.model_dump(mode="json")
        if not params.question_plan.requirements.require_parent:
            requirements.pop("require_parent")
        for key in ("total_count", "minimum_per_chapter"):
            requirements.pop(key, None)
        for quota in requirements.get("quotas", []):
            quota.pop("count", None)
            quota.pop("minimum", None)
        task["requirements"] = requirements
        task["plan_versions"] = [
            params.question_plan.original_version, params.question_plan.simplified_version,
        ]
        if params.question_plan.temporary_chapters:
            task["temporary_chapters"] = [item.model_dump(mode="json")
                                           for item in params.question_plan.temporary_chapters]
    else:
        task["type_difficulties"] = sorted({
            (item.type.value, (item.difficulty or params.difficulty).value) for item in params.types
        })
    payload = {
        "user": ctx.user.id, "session": ctx.session.id, "task": task,
        "directive": directive, "difficulty_note": slots.get("difficulty_note"),
        "mixed_difficulty": slots.get("mixed_difficulty"), "material": material,
        "attachment_reads": _attachment_identity(ctx, slots, material),
    }
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _candidate_params(question: Question, params: GenerateParams) -> GenerateParams | None:
    plan = params.question_plan
    if plan is None:
        return params if question.target_chapter == params.target_chapter else None
    allocation = next((item for item in plan.allocations if (
        item.target_chapter == question.target_chapter and item.type == question.type
        and item.difficulty == question.difficulty
    )), None)
    if allocation is None:
        return None
    return params.model_copy(update={
        "target_chapter": allocation.target_chapter,
        "scope": allocation.target_chapter.title if allocation.target_chapter else params.scope,
    })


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
    published_questions: list[Question] | None = None,
    chapter_evidence: _ChapterEvidence | None = None,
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
    independent = attachment_only(params)
    evidence = chapter_evidence or _ChapterEvidence.load(params, cancel_check)

    def chapter_originals(round_params: GenerateParams) -> tuple[list[dict], bool]:
        cancel_check()
        return evidence.exercise_blocks(round_params)

    def chapter_retrieve(round_params: GenerateParams, query: str) -> list[dict]:
        return evidence.retrieve(
            round_params, query, cancel_check, {block["chunk_id"] for block in selected},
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
    tools = sdk_tools.material_tools(material_ctx, remember, pinned, include_chunk_ids=True)
    if not independent:
        tools = [*tools, select_generation_material]
    if evidence.materials:
        def check_material_access() -> None:
            cancel_check()
            if ctx.check_access is not None:
                ctx.check_access()

        @function_tool(failure_error_function=None)
        def document_sources() -> dict:
            """读取计划冻结的章节及材料版本。"""
            check_material_access()
            return {"original_version": params.original_version,
                    "simplified_version": params.simplified_version,
                    "chapters": [item.chapter.id for item in evidence.materials.values()]}

        @function_tool(failure_error_function=None)
        def search_material(query: str, chapter_id: str) -> list[dict]:
            """在计划章节的裁剪材料内检索，chapter_id 必须属于当前计划。"""
            check_material_access()
            allowed_chapters = ([item.target_chapter for item in params.question_plan.allocations]
                                if params.question_plan else [params.target_chapter])
            chapter = next((item for item in allowed_chapters
                            if item is not None and item.id == chapter_id), None)
            if chapter is None:
                raise ValueError("只能检索计划中的目标章节")
            scoped = params.model_copy(update={"target_chapter": chapter, "scope": chapter.title})
            blocks = evidence.retrieve(scoped, query, cancel_check, set())
            for block in blocks:
                remember(block, block["text"])
            return blocks

        @function_tool(failure_error_function=None)
        def read_chat_attachment(chapter_id: str) -> str:
            """读取经目标章节原文逐题核对后的附件材料，未映射材料不会暴露。"""
            check_material_access()
            allowed_chapters = ([item.target_chapter for item in params.question_plan.allocations]
                                if params.question_plan else [params.target_chapter])
            chapter = next((item for item in allowed_chapters
                            if item is not None and item.id == chapter_id), None)
            if chapter is None:
                raise ValueError("只能读取计划中的目标章节附件材料")
            scoped = params.model_copy(update={"target_chapter": chapter, "scope": chapter.title})
            return question_gen.verified_chapter_attachment(
                scoped, attachment_context, chapter_originals, cancel_check,
            )

        tools = [
            document_sources, search_material, read_chat_attachment, select_generation_material,
        ]

    review_bind = db.get_bind()
    progress_lock = RLock()

    def delivery_progress(percent: int, stage: str) -> None:
        with progress_lock:
            progress(percent, stage)

    def candidate_progress(percent: int, stage: str) -> None:
        with progress_lock:
            review_progress(percent, stage)

    def review(
        pool: list[Question], review_params: GenerateParams, _stems: list[str],
    ) -> tuple[list[Question], question_review.ReviewStats]:
        cancel_check()
        if not independent and review_params.target_chapter is not None:
            evidence.for_params(review_params)
        with Session(bind=review_bind) as review_db:
            return question_review.review_questions(
                review_db, user_id, pool, review_params, doc_name, api_key, None,
                progress=candidate_progress, cancel_check=cancel_check, deduplicate=False,
                attachment_context=attachment_context,
                chapter_original_blocks_fn=None if independent else chapter_originals,
            )

    def refill(
        refill_params: GenerateParams, stems: list[str], report: Progress, on_failure: FailureCB,
    ) -> list[Question]:
        def selected_blocks(_query: str) -> list[dict]:
            cancel_check()
            return list(selected)

        if not independent and refill_params.target_chapter is not None:
            evidence.for_params(refill_params)

        return question_gen.generate_questions(
            refill_params, doc_name, scope=refill_params.scope, mixed_difficulty=mixed_difficulty,
            difficulty_note=difficulty_note, existing_stems=stems, api_key=api_key,
            directive=directive, progress_cb=report, cancel_check=cancel_check,
            allow_partial=True, on_failure=on_failure,
            original_retrieve_fn=selected_blocks if selected else None,
            attachment_context=attachment_context,
            chapter_retrieve_fn=None if independent else chapter_retrieve,
            chapter_original_blocks_fn=None if independent else chapter_originals,
        )

    requested = (params.question_plan.total_count if params.question_plan is not None
                 else sum(item.count for item in params.types))
    with trace_stage("delivery.workflow", count=requested) as details:
        details["initial_candidates"] = len(candidates)
        questions, stats, groups = review_with_refill(
            candidates, params, requested, existing_stems, review, refill,
            progress_cb=delivery_progress, cancel_check=cancel_check, initial_events=initial_events,
            deduper=deduper, preapproved_originals=preapproved_originals,
            preapproved_questions=preapproved_questions,
            api_key=api_key, material_tools=tools, attachment_context=attachment_context,
            published_questions=published_questions,
        )
        details.update(delivered_count=len(questions), group_count=len(groups),
                       status=stats.delivery_status)
    return QuestionTurnResult(
        questions, stats, groups,
        params.question_plan.total_count if params.question_plan else requested,
    )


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
    chapter_delivery: ChapterDelivery | None = None


def _chapter_delivery(
    params: GenerateParams, questions: list[Question], groups: list[GenerationReviewGroup],
) -> ChapterDelivery | None:
    plan = params.question_plan
    if plan is None:
        return None
    chapters = {row.target_chapter.id: row.target_chapter for row in plan.allocations
                if row.target_chapter is not None}
    if not chapters:
        return None
    actual = list({question.id: question for question in questions}.values())
    items = []
    order = {chapter.id: index for index, chapter in enumerate(plan.catalog)}
    for chapter in sorted(chapters.values(), key=lambda chapter: order.get(chapter.id, len(order))):
        allocations = [row for row in plan.allocations if row.target_chapter == chapter]
        subset = [question for question in actual if question.target_chapter == chapter]
        expected = Counter()
        for row in allocations:
            expected[row.type, row.difficulty] += row.count
        counts = Counter((question.type, question.difficulty) for question in subset)
        missing = list(dict.fromkeys(kind for (kind, tier), count in expected.items()
                                     if counts[kind, tier] < count))
        reasons = []
        if counts != expected:
            reasons.append("实际章节、题型、难度或数量未达到计划")
        for group in groups:
            if group.target_chapter == chapter and group.missing:
                reasons.extend(group.rejections)
                reasons.extend(group.generation_events)
        original = sum(question.classification == "original" for question in subset)
        source_rules: list[QuestionRequirements | ChapterSourceRequirement] = [plan.requirements, *(
            rule for rule in plan.requirements.chapter_sources if rule.target_chapter == chapter
        )]
        for rule in source_rules:
            if rule.allowed_sources and any(
                q.source_mode not in rule.allowed_sources for q in subset
            ):
                reasons.append("实际取材不符合章节来源授权")
            # Global original limits apply across the entire task, not independently per chapter.
            relevant = actual if rule is plan.requirements else subset
            originals = sum(q.classification == "original" for q in relevant)
            if (rule.maximum_original_count is not None
                    and originals > rule.maximum_original_count):
                reasons.append("实际原题数量超过上限")
            if (rule.maximum_original_percent is not None
                    and originals * 100 > len(relevant) * rule.maximum_original_percent):
                reasons.append("实际原题占比超过上限")
        items.append(ChapterDeliveryItem(
            chapter=chapter, requested=sum(expected.values()), delivered=len(subset),
            original=original, missing_types=missing, reasons=list(dict.fromkeys(reasons)),
            complete=not reasons,
        ))
    return ChapterDelivery(chapters=items)


def _publication_errors(params: GenerateParams, questions: list[Question]) -> list[str]:
    """Check non-negotiable evidence/source limits even for an authorized partial batch."""
    plan = params.question_plan
    if plan is None:
        return []
    errors = []
    source_classes = {"original": "original", "variant_data": "variant",
                      "variant_context": "variant", "new": "innovative"}
    for question in questions:
        if _candidate_params(question, params) is None:
            errors.append("实际题目不属于计划的章节、题型或难度")
        if source_classes.get(question.source_mode or "") != question.classification:
            errors.append("实际题目的来源与分类不一致")
    scopes: list[
        tuple[ChapterReference | None, QuestionRequirements | ChapterSourceRequirement]
    ] = [(None, plan.requirements)]
    scopes.extend((rule.target_chapter, rule) for rule in plan.requirements.chapter_sources)
    for chapter, rule in scopes:
        subset = [q for q in questions if chapter is None or q.target_chapter == chapter]
        original = sum(q.classification == "original" for q in subset)
        if rule.allowed_sources and any(q.source_mode not in rule.allowed_sources for q in subset):
            errors.append("实际题目超出来源授权")
        if rule.maximum_original_count is not None and original > rule.maximum_original_count:
            errors.append("实际原题数量超过上限")
        if (rule.maximum_original_percent is not None
                and original * 100 > len(subset) * rule.maximum_original_percent):
            errors.append("实际原题占比超过上限")
    return list(dict.fromkeys(errors))


def migrate_legacy_question_state(
    slots: dict, frozen_plan: dict[str, object] | None = None,
) -> dict:
    """Keep explicit legacy requirements for catalog-backed canonical planning."""
    state = deepcopy(slots)
    if frozen_plan is not None:
        state["legacy_chapter_plan"] = deepcopy(frozen_plan)
        requirements = frozen_plan.get("requirements")
        if state.get("chapter_requirements") is None and isinstance(requirements, dict):
            state["chapter_requirements"] = deepcopy(requirements)
    if state.get("chapter_requirements") is not None and not state.get("question_plan"):
        state.pop(PENDING_QUESTION_BATCH, None)
    return state


def _prepare_question_turn(
    ctx: ChatContext, mode: str, *, execute: Callable[[ChatContext], dict],
    cancel_check: Callable[[], None], review_progress: Progress,
    keep_slots_on_failure: bool, prior_shortage: dict | None,
) -> PreparedQuestionTurn:
    """Resolve the generation, clarification, shortage or failure before committing a turn."""
    generation_params: GenerateParams | None = None
    initial_events = GenerationEvents()
    ctx = replace(ctx, slot_state=migrate_legacy_question_state(ctx.slot_state))

    def begin(params: GenerateParams) -> None:
        nonlocal generation_params
        if (params.kb_id, params.doc_id) != question_planning.material_ids(ctx):
            raise ValueError("出题材料与当前会话不一致")
        generation_params = params
        if ctx.on_generate is not None:
            ctx.on_generate(params)
        if attachment_only(params):
            return
        from app.services.rag import pdf_context

        pdf_context.set_scope(material_retrieval.MaterialScope(
            params.kb_id, params.doc_id, params.original_version, params.simplified_version,
        ))

    try:
        result = execute(replace(
            ctx, on_generate=begin, on_generation_failure=initial_events.record,
        ))
    except chat_flow.NeedConfirmError as exc:
        result = chat_flow.original_shortage_result(ctx.slot_state, exc)
    except LLMError as exc:
        observe_failure(exc, "question_turn", terminal=True)
        return PreparedQuestionTurn(
            friendly_error(exc), ctx.slot_state, False, generation_params,
            failure_code=error_code(exc),
            delivery_status="failed", delivery_reason=exc.provider_block_reason or error_code(exc).value,
        )

    raw_failure = result.get("generation_error")
    failure_code = RunErrorCode(raw_failure) if raw_failure is not None else None
    prepared = PreparedQuestionTurn(
        result.get("reply", ""), result.get("slot_state", ctx.slot_state), result.get("done", False),
        generation_params, failure_code=failure_code, shortage=result.get("original_shortage"),
        approved_originals=result.get("approved_originals", []),
    )
    if (result.get("question_task_action") or result.get("task_action")) == "new":
        slots = dict(ctx.slot_state)
        slots.pop(QUESTION_PROGRESS, None)
        slots.pop(PENDING_QUESTION_BATCH, None)
        ctx = replace(ctx, slot_state=slots)
        prepared.slots.pop(QUESTION_PROGRESS, None)
        prepared.slots.pop(PENDING_QUESTION_BATCH, None)
    if failure_code is not None:
        prepared.delivery_status = (
            "waiting_input" if failure_code == RunErrorCode.NEED_CONFIRM else "failed"
        )
        prepared.delivery_reason = failure_code.value
    if not result.get("questions") and (generation_params is None or failure_code is not None):
        return prepared

    candidates = [item if isinstance(item, Question) else Question.model_validate(item)
                  for item in result.get("questions", [])]
    params = generation_params or generation.build_params_from_slots(
        prepared.slots, *question_planning.material_ids(ctx),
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
    content_signature = _content_signature(
        ctx, params, prepared.slots, directive, generation_material,
    )
    attachment_fingerprint = None
    if generation_material:
        material = json.dumps([
            params.scope, generation_material,
            _attachment_identity(ctx, prepared.slots, generation_material),
        ], ensure_ascii=False, sort_keys=True)
        attachment_fingerprint = sha256(material.encode()).hexdigest()
    try:
        if attachment_only(params):
            if not generation_material.strip():
                if ctx.images:
                    prepared.reply = "截图中未识别出完整母题，请补充清晰截图或上传题目正文。"
                    prepared.slots["parent_confirmation_pending"] = True
                    prepared.done = False
                    prepared.failure_code = RunErrorCode.NEED_CONFIRM
                    prepared.delivery_reason = "parent_material_required"
                    return prepared
                raise ValueError("请提供可用的附件正文")
            if params.question_plan and any(
                item.target_chapter for item in params.question_plan.allocations
            ):
                catalog = question_planning.attachment_catalog(generation_material)
                if any(item.target_chapter is not None and item.target_chapter not in catalog
                       for item in params.question_plan.allocations):
                    raise ValueError("当前附件与计划章节不一致，请重新确认出题范围")
        evidence = _ChapterEvidence.load(params, cancel_check)
    except ValueError as exc:
        prepared.reply = str(exc)
        prepared.done = False
        prepared.failure_code = RunErrorCode.GENERATION_ERROR
        prepared.delivery_status = "waiting_input"
        prepared.delivery_reason = "chapter_material_unavailable"
        return prepared
    try:
        progress_state = QuestionProgress.model_validate(
            ctx.slot_state.get(QUESTION_PROGRESS) or {},
        )
    except ValidationError:
        progress_state = QuestionProgress()
    published_ids = set(progress_state.published_question_ids)
    candidates = [question for question in candidates if question.id not in published_ids]

    def restored(candidate: PendingCandidate, same_material: bool) -> Question | None:
        candidate_params = _candidate_params(candidate.question, params)
        if candidate_params is None:
            return None
        return candidate.restore(
            candidate_params, same_attachment_material=same_material,
            chapter_original_blocks_fn=evidence.exercise_blocks,
            attachment_context=generation_material,
        )

    published: list[Question] = []
    if progress_state.content_signature == content_signature:
        with Session(ctx.db.get_bind()) as reader:
            published = load_published_questions(
                reader, ctx.user.id, params, progress_state,
                same_attachment_material=(
                    attachment_fingerprint is not None
                    and progress_state.attachment_fingerprint == attachment_fingerprint
                ), chapter_original_blocks_fn=evidence.exercise_blocks,
                attachment_context=generation_material,
            )
    else:
        progress_state.published_questions = []

    def save_checkpoint(questions: list[Question]) -> None:
        checkpoint = {question.id: question for question in questions
                      if question.id not in published_ids}
        prepared.slots[PENDING_QUESTION_BATCH] = PendingQuestionBatch(
            signature=_task_signature(ctx, params, prepared.slots, directive, generation_material),
            content_signature=content_signature, attachment_fingerprint=attachment_fingerprint,
            candidates=[PendingCandidate(
                question=question,
                parent=question.parent if isinstance(question, QuestionWithParent) else None,
            ) for question in checkpoint.values()],
        ).model_dump(mode="json")

    if params.question_plan is not None or QUESTION_PROGRESS in ctx.slot_state:
        progress_state.task_signature = signature
        progress_state.content_signature = content_signature
        progress_state.attachment_fingerprint = attachment_fingerprint
        progress_state.bank_id = params.kb_id
        prepared.slots[QUESTION_PROGRESS] = progress_state.model_dump(mode="json")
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
            question = restored(candidate, same_material)
            if question is not None and question.id not in published_ids:
                previous.append(question)
                retained.append(candidate)
        if len(retained) != len(pending.candidates):
            if retained:
                pending.candidates = retained
                prepared.slots[PENDING_QUESTION_BATCH] = pending.model_dump(mode="json")
            else:
                prepared.slots.pop(PENDING_QUESTION_BATCH, None)
        if (pending.signature == signature
                or pending.content_signature == content_signature):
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
            published_questions=published, chapter_evidence=evidence,
            ctx=ctx,
        )
    except chat_flow.ParentRequired as exc:
        cancel_check()
        prepared.reply = str(exc)
        prepared.slots = {**prepared.slots, "parent_confirmation_pending": True}
        prepared.done = False
        prepared.failure_code = RunErrorCode.NEED_CONFIRM
        prepared.delivery_reason = "parent_material_required"
        if exc.approved_questions or approved:
            save_checkpoint(exc.approved_questions or approved)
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
                if QUESTION_PROGRESS in prepared.slots:
                    prior_slots[QUESTION_PROGRESS] = prepared.slots[QUESTION_PROGRESS]
                prepared.slots = prior_slots
            if isinstance(exc, LLMError):
                observe_failure(exc, "question_turn", terminal=True)
                prepared.delivery_reason = exc.provider_block_reason or prepared.delivery_reason
            prepared.reply = friendly_error(exc)
        return prepared

    prepared.questions = delivery.questions
    prepared.groups = delivery.groups
    status = delivery.stats.delivery_status
    published_ids.update(question.id for question in published)
    prepared.questions = [
        question for question in delivery.questions if question.id not in published_ids
    ]
    prepared.chapter_delivery = _chapter_delivery(
        params, [*published, *prepared.questions], delivery.groups,
    )
    actual = [*published, *prepared.questions]
    errors = _publication_errors(params, actual)
    if status == "complete" and params.question_plan is not None:
        try:
            errors.extend(question_planning.validate_actual(params.question_plan, actual))
        except ValueError as exc:
            errors.append(str(exc))
    if errors and status in ("complete", "partial"):
        save_checkpoint(prepared.questions)
        prepared.questions = []
        prepared.done = False
        prepared.delivery_status = "waiting_input"
        prepared.delivery_reason = "actual_requirements_unmet"
        prepared.reply = "实际交付未通过最终约束核验：" + "；".join(dict.fromkeys(errors))
        prepared.chapter_delivery = _chapter_delivery(params, published, delivery.groups)
        return prepared
    prepared.delivery_status = status
    prepared.delivery_reason = delivery.stats.delivery_reason or {
        "complete": "requirements_satisfied", "partial": "quota_shortfall",
        "waiting_input": "clarification_required", "budget_exhausted": "turn_budget_exhausted",
    }[status]
    prepared.done = status in ("complete", "partial")
    if status == "waiting_input":
        prepared.reply = delivery.stats.clarification or "请补充出题要求后继续。"
        save_checkpoint(delivery.questions)
        prepared.questions = []
        prepared.chapter_delivery = _chapter_delivery(params, published, delivery.groups)
        return prepared
    if status == "budget_exhausted":
        save_checkpoint(delivery.questions)
        prepared.reply = "本轮出题预算已用尽，尚未完成要求。请调整要求后重试。"
        prepared.failure_code = RunErrorCode.GENERATION_ERROR
        prepared.questions = []
        prepared.chapter_delivery = _chapter_delivery(params, published, delivery.groups)
        return prepared
    prepared.reply = chat_flow.build_result_reply(
        len(actual), delivery.requested, delivery.stats, scope=params.scope or None,
        groups=delivery.groups, type_label=(TYPE_LABELS[params.types[0].type] if len(params.types) == 1
                                          else f"{len(params.types)} 类题型组合"),
    )
    if published:
        prepared.reply = (
            f"本轮新增 {len(prepared.questions)} 道，累计 {len(actual)} 道。\n" + prepared.reply
        )
    prepared.slots.pop(PENDING_QUESTION_BATCH, None)
    if delivery.questions:
        prepared.slots["types"] = []
        for key in (SCOPE_ATTACHMENT_REFERENCES, "image_exercise", "image_note", "screenshot_scope"):
            prepared.slots.pop(key, None)
    return prepared


def prepare_question_turn(
    ctx: ChatContext, mode: str, *, execute: Callable[[ChatContext], dict],
    cancel_check: Callable[[], None], review_progress: Progress,
    keep_slots_on_failure: bool, prior_shortage: dict | None,
    continue_task: bool | None = None,
) -> PreparedQuestionTurn:
    """Prepare a turn; callers mark explicit new requests with ``continue_task=False``."""
    from app.services.rag import pdf_context

    raw_progress = ctx.slot_state.get(QUESTION_PROGRESS)
    closed = isinstance(raw_progress, dict) and raw_progress.get("active") is False
    if continue_task is False or closed:
        slots = dict(ctx.slot_state)
        # Preserve closure for the planner, without retaining any reusable publication evidence.
        slots[QUESTION_PROGRESS] = {"active": False}
        slots.pop(PENDING_QUESTION_BATCH, None)
        ctx = replace(ctx, slot_state=slots)
    cancel_check()

    def prepare() -> PreparedQuestionTurn:
        return _prepare_question_turn(
            ctx, mode, execute=execute, cancel_check=cancel_check, review_progress=review_progress,
            keep_slots_on_failure=keep_slots_on_failure, prior_shortage=prior_shortage,
        )

    bank_id, document_id = question_planning.material_ids(ctx)
    if not document_id:
        prepared = prepare()
        prepared.slots.pop("_pdf_evidence", None)
    else:
        scope = material_retrieval.pin_material(
            bank_id, document_id, user_id=ctx.user.id,
        )
        chapter_plan = question_planning.continuing_chapter_plan(
            ctx.slot_state, scope.bank_id, scope.document_id,
        )
        if chapter_plan is not None:
            scope = material_retrieval.MaterialScope(
                scope.bank_id, scope.document_id, chapter_plan.original_version,
                chapter_plan.simplified_version,
            )
        if ctx.restoring_pdf_evidence:
            scope = pdf_context.restored_scope(scope, ctx.pdf_evidence)
        if ctx.restoring_pdf_evidence:
            saved = ctx.pdf_evidence
        elif continue_task is False or closed:
            saved = []
        else:
            saved = ctx.pdf_evidence or ctx.slot_state.get("_pdf_evidence", [])
        with pdf_context.use_material(
            scope, ctx.user.id, cancel_check, saved=saved, on_change=ctx.on_pdf_evidence,
        ) as pdf_material:
            prepared = prepare()
            if pdf_material.evidence:
                prepared.slots["_pdf_evidence"] = pdf_material.snapshot()
            else:
                prepared.slots.pop("_pdf_evidence", None)
    if prepared.params is not None and prepared.params.question_plan is not None:
        plan = prepared.params.question_plan
        prepared.slots["question_plan"] = plan.model_dump(mode="json")
        prepared.slots["question_requirements"] = plan.requirements.model_dump(mode="json")
        if plan.requirements.allowed_sources is not None:
            prepared.slots["allowed_sources"] = list(plan.requirements.allowed_sources)
            if len(plan.requirements.allowed_sources) == 1:
                prepared.slots["source_mode"] = plan.requirements.allowed_sources[0]
            else:
                prepared.slots.pop("source_mode", None)
        summary = f"本轮计划共 {plan.total_count} 道。{plan.reason}"
        prepared.reply = summary + ("\n\n" + prepared.reply if prepared.reply else "")
        try:
            progress = QuestionProgress.model_validate(prepared.slots.get(QUESTION_PROGRESS) or {})
        except ValidationError:
            progress = QuestionProgress()
        progress.active = prepared.delivery_status != "complete"
        progress.bank_id = prepared.params.kb_id
        prepared.slots[QUESTION_PROGRESS] = progress.model_dump(mode="json")
    return prepared
