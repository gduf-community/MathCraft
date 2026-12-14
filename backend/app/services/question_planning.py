"""Canonical requirements and finite plans behind the conversation planning seam."""

from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from copy import deepcopy
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
import re
from typing import TYPE_CHECKING

from app.evaluation.question_trace import trace_stage
from app.schemas.question import (
    ChapterReference, ChapterSourceRequirement, Difficulty, GenerateParams, Question,
    QuestionAllocation, QuestionPlan, QuestionRequest,
    QuestionRequirements, QuestionRequirementUpdate, QuestionType, RequirementConstraint,
    RequirementQuota, SourceMode, TypeCount,
    TemporaryChapterRange,
)
from app.services.generation import require_material
from app.services.generation_cancellation import GenerationCanceled

if TYPE_CHECKING:
    from app.services.rag.material_retrieval import MaterialScope
    from app.services.rag.skills import ChatContext


def largest_remainder(total: int, weights: Sequence[int]) -> list[int]:
    """Allocate integer counts exactly, with stable input-order ties."""
    if total < 0 or not weights or any(weight < 0 for weight in weights) or not sum(weights):
        raise ValueError("题量与比例必须有效且比例总和大于零")
    shares = [Fraction(total * weight, sum(weights)) for weight in weights]
    counts = [int(share) for share in shares]
    order = sorted(range(len(weights)), key=lambda i: (-(shares[i] - counts[i]), i))
    for index in order[:total - sum(counts)]:
        counts[index] += 1
    return counts


def _chapter_key(chapter: ChapterReference | None) -> str | None:
    return chapter.id if chapter is not None else None


def _quota_matches(item: QuestionAllocation | Question, quota: RequirementQuota) -> bool:
    return (
        (quota.target_chapter is None
         or _chapter_key(item.target_chapter) == quota.target_chapter.id)
        and (quota.type is None or item.type == quota.type)
        and (quota.difficulty is None or item.difficulty == quota.difficulty)
    )


def _count_errors(
    plan: QuestionPlan, items: Sequence[QuestionAllocation] | Sequence[Question],
) -> list[str]:
    requirements = plan.requirements
    counts = [item.count if isinstance(item, QuestionAllocation) else 1 for item in items]
    total = sum(counts)
    errors = []
    if requirements.total_count is not None and total != requirements.total_count:
        errors.append(f"总题量应为 {requirements.total_count} 道，实际 {total} 道")
    chapter_ids = {chapter.id for chapter in requirements.chapters}
    if requirements.all_chapters:
        chapter_ids = {chapter.id for chapter in plan.catalog}
    for chapter_id in chapter_ids:
        amount = sum(n for item, n in zip(items, counts)
                     if _chapter_key(item.target_chapter) == chapter_id)
        if amount < (requirements.minimum_per_chapter or 1):
            errors.append(f"章节 {chapter_id} 未达到每章最低题量")
    for quota in requirements.quotas:
        amount = sum(n for item, n in zip(items, counts) if _quota_matches(item, quota))
        if quota.count is not None and amount != quota.count:
            errors.append(f"明确配额未满足：{quota.model_dump(mode='json', exclude_none=True)}")
        if quota.minimum is not None and amount < quota.minimum:
            errors.append(f"最低配额未满足：{quota.model_dump(mode='json', exclude_none=True)}")
    if requirements.difficulty_weights:
        weights = requirements.difficulty_weights
        if len({row.difficulty for row in weights}) != len(weights):
            errors.append("难度比例不能重复指定同一档")
        expected = largest_remainder(total, [row.weight for row in weights])
        actual = Counter()
        for item, count in zip(items, counts):
            actual[item.difficulty] += count
        expected_counts = {row.difficulty: n for row, n in zip(weights, expected)}
        if any(actual[level] != expected_counts.get(level, 0) for level in Difficulty):
            errors.append("难度比例必须按最大余数法分配整数题量")
    return errors


def validate_plan(plan: QuestionPlan) -> QuestionPlan:
    """Reject quotas that weaken hard requirements or invent chapter identities."""
    plan = QuestionPlan.model_validate(plan)
    req = plan.requirements
    catalog = {chapter.id: chapter for chapter in plan.catalog}
    if len(catalog) != len(plan.catalog):
        raise ValueError("章节目录包含重复标识")
    chapters = [*req.chapters,
                *(q.target_chapter for q in req.quotas if q.target_chapter is not None),
                *(row.target_chapter for row in req.chapter_sources)]
    if req.all_chapters and not (catalog and plan.original_version and (
        plan.catalog_complete or plan.unresolved_scope
    )):
        raise ValueError("完整教材目录尚未核验，请先定位可核验章节并说明待定位范围")
    temporary_ids = set()
    occupied: list[tuple[int, int]] = []
    for chapter_range in plan.temporary_chapters:
        if (chapter_range.original_version != plan.original_version
                or catalog.get(chapter_range.reference.id) != chapter_range.reference):
            raise ValueError("临时章节必须绑定计划的固定原文版本与章节标识")
        if chapter_range.reference.id in temporary_ids or any(
            chapter_range.start_paragraph <= end and start <= chapter_range.end_paragraph
            for start, end in occupied
        ):
            raise ValueError("临时章节范围重复或重叠")
        temporary_ids.add(chapter_range.reference.id)
        occupied.append((chapter_range.start_paragraph, chapter_range.end_paragraph))
    if plan.temporary_chapters and plan.catalog_complete:
        raise ValueError("临时章节不能证明全书目录完整")
    if (chapters or any(row.target_chapter is not None for row in plan.allocations)) and (
        not catalog or not plan.original_version
    ):
        raise ValueError("章节计划必须绑定真实目录和已发布原文版本")
    for chapter in chapters:
        if catalog.get(chapter.id) != chapter:
            raise ValueError("需求章节不在当前固定版本目录中")
    selected = {chapter.id for chapter in req.chapters}
    if req.all_chapters:
        selected = set(catalog)
    errors = [*requirement_conflicts(req, plan.catalog), *_count_errors(plan, plan.allocations)]
    keys: set[tuple[str | None, QuestionType, Difficulty]] = set()
    for row in plan.allocations:
        key = (_chapter_key(row.target_chapter), row.type, row.difficulty)
        if key in keys:
            errors.append("计划含重复章节、题型和难度配额")
        keys.add(key)
        if (
            row.target_chapter is not None
            and catalog.get(row.target_chapter.id) != row.target_chapter
        ):
            errors.append("计划章节不在当前固定版本目录中")
        if selected and key[0] not in selected:
            errors.append("计划包含授权章节之外的配额")
        if req.allowed_types is not None and row.type not in req.allowed_types:
            errors.append("计划包含用户未允许的题型")
        if req.difficulties is not None and row.difficulty not in req.difficulties:
            errors.append("计划包含用户未允许的难度")
    ids = [item.id for item in req.constraints]
    if any(not identifier for identifier in ids) or len(set(ids)) != len(ids):
        errors.append("文字约束需要唯一且稳定的标识")
    forced_originals = 0
    for chapter in [None, *plan.catalog]:
        permissions = set(
            req.allowed_sources or ("original", "variant_data", "variant_context", "new"),
        )
        limits = ([(req.maximum_original_percent, req.maximum_original_count)]
                  if chapter is None else [])
        for source in req.chapter_sources:
            if chapter is not None and source.target_chapter.id == chapter.id:
                if source.allowed_sources is not None:
                    permissions.intersection_update(source.allowed_sources)
                limits.append((source.maximum_original_percent, source.maximum_original_count))
        amount = sum(row.count for row in plan.allocations
                     if chapter is None or row.target_chapter == chapter)
        if amount and not permissions:
            errors.append("全局与章节取材权限互相冲突")
        if chapter is not None and permissions == {"original"}:
            forced_originals += amount
        if amount and permissions == {"original"} and any(
            (percent is not None and percent < 100)
            or (count is not None and count < amount) for percent, count in limits
        ):
            errors.append("只允许原题与原题上限冲突")
    if (
        req.maximum_original_percent is not None
        and forced_originals * 100 > plan.total_count * req.maximum_original_percent
    ) or (
        req.maximum_original_count is not None
        and forced_originals > req.maximum_original_count
    ):
        errors.append("章节明确来源所需原题超过全局原题上限")
    if not req.scope.strip() and not (req.all_chapters or req.chapters):
        errors.append("需要明确考查知识点或教材范围")
    if plan.total_count > 10000:
        errors.append("本轮计划题量超过上限")
    if errors:
        raise ValueError("；".join(dict.fromkeys(errors)))
    return plan


def validate_actual(plan: QuestionPlan, questions: Sequence[Question]) -> list[str]:
    """Report actual quota and global/chapter source violations using delivered counts."""
    plan = validate_plan(plan)
    errors = _count_errors(plan, questions)
    expected = Counter({(_chapter_key(row.target_chapter), row.type, row.difficulty): row.count
                        for row in plan.allocations})
    actual = Counter((_chapter_key(q.target_chapter), q.type, q.difficulty) for q in questions)
    catalog = {chapter.id: chapter for chapter in plan.catalog}
    if any(q.target_chapter is not None and catalog.get(q.target_chapter.id) != q.target_chapter
           for q in questions):
        errors.append("实际交付章节身份与固定目录不一致")
    if actual != expected:
        errors.append("实际交付与计划的章节、题型、难度或数量不一致")
    req = plan.requirements
    scopes: list[
        tuple[ChapterReference | None, list[SourceMode] | None, int | None, int | None]
    ] = [
        (None, req.allowed_sources, req.maximum_original_percent, req.maximum_original_count),
    ]
    scopes.extend((row.target_chapter, row.allowed_sources,
                   row.maximum_original_percent, row.maximum_original_count)
                  for row in req.chapter_sources)
    for chapter, allowed, percent, limit in scopes:
        subset = [q for q in questions
                  if chapter is None or _chapter_key(q.target_chapter) == chapter.id]
        label = chapter.title if chapter else "全局"
        originals = sum(q.source_mode == "original" or q.classification == "original"
                        for q in subset)
        if allowed is not None and any(
            ("original" if q.classification == "original" else q.source_mode) not in allowed
            for q in subset
        ):
            errors.append(f"{label}实际取材不符合明确授权")
        if percent is not None and originals * 100 > len(subset) * percent:
            errors.append(f"{label}原题比例超过 {percent}%")
        if limit is not None and originals > limit:
            errors.append(f"{label}原题数量超过 {limit} 道")
    return list(dict.fromkeys(errors))


def _identify_constraints(requirements: QuestionRequirements) -> QuestionRequirements:
    constraints = [item.model_copy(update={
        "id": item.id or "constraint_" + sha256(item.text.encode()).hexdigest()[:24],
    })
                   for item in requirements.constraints]
    chapters = {(row.id, row.title): row for row in requirements.chapters}
    return requirements.model_copy(update={
        "constraints": constraints, "chapters": list(chapters.values()),
    })


def requirements_from_state(state: dict) -> QuestionRequirements:
    """Lazily convert legacy explicit slots without making AI allocations explicit."""
    if isinstance(raw := state.get("question_requirements"), dict):
        return _identify_constraints(QuestionRequirements.model_validate(raw))
    if isinstance(raw_plan := state.get("question_plan"), dict):
        return _identify_constraints(QuestionPlan.model_validate(raw_plan).requirements)
    fields = {key: state[key] for key in (
        "scope", "allowed_sources", "maximum_original_percent", "maximum_original_count",
        "detailed_analysis", "require_parent",
    ) if key in state}
    if state.get("source_mode") and not fields.get("allowed_sources"):
        fields["allowed_sources"] = [state["source_mode"]]
    if state.get("total_count") is not None:
        fields["total_count"] = state["total_count"]
    rows = [row for row in state.get("types", []) if isinstance(row, dict)]
    if rows:
        fields["allowed_types"] = list(dict.fromkeys(row["type"] for row in rows))
        fields["quotas"] = [RequirementQuota(
            type=row["type"], count=row.get("count"),
            difficulty=row.get("difficulty"), minimum=1 if row.get("count") is None else None,
        ) for row in rows]
        grouped: dict[tuple[QuestionType | None, Difficulty | None], RequirementQuota] = {}
        for quota in fields["quotas"]:
            key = (quota.type, quota.difficulty)
            prior = grouped.get(key)
            if prior is not None and prior.count is not None and quota.count is not None:
                grouped[key] = prior.model_copy(update={"count": prior.count + quota.count})
            else:
                grouped[key] = quota
        fields["quotas"] = list(grouped.values())
    if state.get("difficulty") and not state.get("mixed_difficulty"):
        fields["difficulties"] = [state["difficulty"]]
    fields["constraints"] = [RequirementConstraint(text=text)
                             for text in state.get("constraints", [])
                             if isinstance(text, str) and text.strip()]
    legacy = state.get("chapter_requirements")
    if isinstance(legacy, dict):
        for key in ("all_chapters", "minimum_per_chapter", "allowed_sources", "detailed_analysis"):
            if key in legacy:
                fields[key] = legacy[key]
        # Keep unresolved legacy chapter selectors as explicit text until catalog resolution.
        for selector in legacy.get("chapters") or []:
            if isinstance(selector, str):
                fields["constraints"].append(RequirementConstraint(text=f"指定章节：{selector}"))
        if legacy.get("required_types"):
            fields["constraints"].append(RequirementConstraint(
                text=f"每章必需题型：{legacy['required_types']}",
            ))
    return _identify_constraints(QuestionRequirements.model_validate(fields))


def migrate_legacy_requirements(state: dict, facts: dict) -> dict:
    """Resolve old explicit chapter requirements atomically against a pinned real catalog."""
    legacy = state.get("chapter_requirements")
    if not isinstance(legacy, dict):
        if state.get("legacy_chapter_plan") and not state.get("question_requirements"):
            raise ValueError("旧按章计划缺少明确要求记录，请明确要覆盖的章节与原要求。")
        return dict(state)
    from app.services.rag.chapter_material import matches_chapter_selector

    catalog = [ChapterReference.model_validate(row) for row in facts.get("catalog", [])]
    current = state.get("question_requirements")
    resolved = current.get("chapters") if isinstance(current, dict) else None
    selectors = ([row["id"] for row in resolved] if resolved else legacy.get("chapters")) or []
    if not catalog or not facts.get("original_version"):
        raise ValueError("旧按章要求尚无可核验目录，请补充教材或明确可核验章节。")
    selected_ids = set()
    for selector in selectors:
        matches = [chapter for chapter in catalog if chapter.id == selector
                   or matches_chapter_selector(chapter.title, str(selector))]
        if len(matches) != 1:
            raise ValueError(f"旧要求中的章节「{selector}」无法唯一定位，请明确对应章节。")
        selected_ids.add(matches[0].id)
    chapters = [chapter for chapter in catalog if not selectors or chapter.id in selected_ids]
    base = {key: value for key, value in state.items()
            if key not in ("chapter_requirements", "chapter_difficulty", "legacy_chapter_plan")}
    req = requirements_from_state(base)
    data = req.model_dump(mode="json")
    data.update(all_chapters=not bool(selectors), chapters=chapters)
    for key in ("minimum_per_chapter", "detailed_analysis"):
        if legacy.get(key) is not None:
            data[key] = legacy[key]
    quotas = list(req.quotas)
    sources = list(req.chapter_sources)
    for chapter in chapters:
        for kind in legacy.get("required_types") or []:
            quotas.append(RequirementQuota(target_chapter=chapter, type=kind, minimum=1))
        for row in legacy.get("type_quotas") or []:
            quotas.append(RequirementQuota(
                target_chapter=chapter, type=row["type"],
                **{"count" if row.get("exact", True) else "minimum": row["count"]},
            ))
        source = {key: legacy[key]
                  for key in (
                      "allowed_sources", "maximum_original_percent", "maximum_original_count",
                  )
                  if legacy.get(key) is not None}
        if source:
            sources.append(ChapterSourceRequirement(target_chapter=chapter, **source))
    data["quotas"] = [row.model_dump(mode="json") for row in quotas]
    data["chapter_sources"] = [row.model_dump(mode="json") for row in sources]
    if state.get("chapter_difficulty") is not None:
        data["difficulties"] = [Difficulty(state["chapter_difficulty"])]
    base["question_requirements"] = _identify_constraints(
        QuestionRequirements.model_validate(data),
    ).model_dump(mode="json")
    return base


def requirement_conflicts(
    requirements: QuestionRequirements, catalog: Sequence[ChapterReference] = (),
) -> list[str]:
    """Find provable hard-requirement contradictions without choosing automatic quotas."""
    req = requirements
    selected = list(catalog) if req.all_chapters else req.chapters
    referenced = [q.target_chapter for q in req.quotas if q.target_chapter is not None]
    referenced.extend(row.target_chapter for row in req.chapter_sources)
    chapters = list({chapter.id: chapter for chapter in [*selected, *referenced]}.values())
    chapter_ids = list(dict.fromkeys(chapter.id for chapter in selected))
    # Unrestricted chapter quotas may coexist with ordinary unchaptered allocations.
    chapter_domain = chapter_ids or list(dict.fromkeys([
        *(chapter.id for chapter in catalog),
        *(chapter.id for chapter in referenced), "__unscoped__",
    ]))
    domains = (chapter_domain, list(dict.fromkeys(req.allowed_types or QuestionType)),
               list(dict.fromkeys(req.difficulties or Difficulty)))
    quotas = list(req.quotas)
    quotas.extend(RequirementQuota(target_chapter=chapter, minimum=req.minimum_per_chapter or 1)
                  for chapter in selected)
    rows = [((_chapter_key(q.target_chapter), q.type, q.difficulty), q) for q in quotas]
    errors = []
    for values, quota in rows:
        if any(value is not None and value not in domain
               for value, domain in zip(values, domains)) and (quota.count or quota.minimum):
            errors.append("明确配额与允许的章节、题型或难度冲突")
        if quota.count is not None and (quota.minimum or 0) > quota.count:
            errors.append("同一配额的最低题量超过明确数量")
    if req.total_count is not None and req.difficulties and req.difficulty_weights:
        shares = largest_remainder(req.total_count, [row.weight for row in req.difficulty_weights])
        if any(count and row.difficulty not in req.difficulties
               for row, count in zip(req.difficulty_weights, shares)):
            errors.append("明确难度比例要求分配用户未允许的难度")

    @lru_cache(maxsize=None)
    def lower_bound(region: tuple) -> int:
        bound = max((max(q.count or 0, q.minimum or 0) for values, q in rows
                     if all(part is None or part == value for part, value in zip(region, values))),
                    default=0)
        for axis, domain in enumerate(domains):
            if region[axis] is None:
                bound = max(bound, sum(lower_bound((*region[:axis], value, *region[axis + 1:]))
                                       for value in domain))
        return bound

    minimum = lower_bound((None, None, None))
    if req.total_count is not None and minimum > req.total_count:
        errors.append(f"明确总题量 {req.total_count} 道少于章节最低量或明确配额所需的 {minimum} 道")
    for values, quota in rows:
        if quota.count is not None and lower_bound(values) > quota.count:
            errors.append("明确配额数量少于其范围内其他硬要求的最低题量")
    permissions = set(req.allowed_sources or ("original", "variant_data", "variant_context", "new"))
    forced_originals = 0
    for chapter in [None, *chapters]:
        allowed = set(permissions)
        caps = ([(req.maximum_original_percent, req.maximum_original_count)]
                if chapter is None else [])
        for source in req.chapter_sources:
            if chapter is not None and source.target_chapter.id == chapter.id:
                if source.allowed_sources is not None:
                    allowed.intersection_update(source.allowed_sources)
                caps.append((source.maximum_original_percent, source.maximum_original_count))
        forced = lower_bound((_chapter_key(chapter), None, None))
        if chapter is not None and not forced:
            continue
        if not allowed:
            errors.append("全局与章节取材权限互相冲突")
        if chapter is not None and allowed == {"original"}:
            forced_originals += forced
        amount = max(1, forced,
                     req.total_count or 0 if chapter is None else 0)
        if allowed == {"original"} and any(
            percent is not None and percent < 100 or count is not None and count < amount
            for percent, count in caps
        ):
            errors.append("只允许原题与原题上限冲突")
    if (
        req.maximum_original_count is not None
        and forced_originals > req.maximum_original_count
    ) or (
        req.maximum_original_percent is not None
        and (req.total_count is not None or req.maximum_original_percent == 0)
        and forced_originals * 100 > (req.total_count or 0) * req.maximum_original_percent
    ):
        errors.append("章节明确来源所需原题超过全局原题上限")
    return list(dict.fromkeys(errors))


def prepare_planning_state(state: dict, *, new_task: bool = False) -> dict:
    """Start completed tasks afresh while retaining scope and explicit source preferences."""
    progress = state.get("question_progress")
    closed = isinstance(progress, dict) and progress.get("active") is False
    # The turn owner removes a closed checkpoint before dispatch; empty legacy types
    # retain that completion signal for already delivered sessions.
    delivered = (progress is None and state.get("types") == [] and state.get("question_plan")
                 and not any(state.get(key) for key in (
                     "pending_question_batch", "original_shortage_pending",
                     "parent_confirmation_pending", "source_clarification_pending",
                     "source_clarification_id", "planning_clarification",
                 )))
    if not (new_task or closed or delivered):
        return dict(state)
    requirements = requirements_from_state(state).model_copy(update={
        "total_count": None, "minimum_per_chapter": None, "quotas": [],
        "allowed_types": None, "difficulties": None, "difficulty_weights": [],
    })
    result = dict(state)
    for key in ("question_plan", "question_progress", "pending_question_batch", "total_count",
                "difficulty", "mixed_difficulty", "difficulty_note", "planning_clarification"):
        result.pop(key, None)
    result["types"] = []
    result["question_requirements"] = requirements.model_dump(mode="json")
    return result


def _append_quotas(
    existing: list[RequirementQuota], additions: list[RequirementQuota],
) -> list[RequirementQuota]:
    def key(row: RequirementQuota) -> tuple[str | None, str | None, QuestionType | None,
                                            Difficulty | None, bool]:
        chapter = row.target_chapter
        return (_chapter_key(chapter), chapter.title if chapter else None,
                row.type, row.difficulty, row.count is None)

    affected = {key(row) for row in additions}
    positions = {}
    combined: list[RequirementQuota] = []
    for row in [*existing, *additions]:
        group = key(row)
        if group not in affected or group not in positions:
            positions[group] = len(combined)
            combined.append(row)
            continue
        index = positions[group]
        prior = combined[index]
        count = None if row.count is None else (prior.count or 0) + row.count
        minimum = (prior.minimum or 0) + (row.minimum or 0)
        if (count or 0) > 100 or minimum > 100:
            raise ValueError("同一章节、题型和难度的配额追加后不能超过 100 道")
        combined[index] = RequirementQuota(
            target_chapter=row.target_chapter, type=row.type, difficulty=row.difficulty,
            count=count, minimum=minimum if minimum or count is None else None,
        )
    return combined


def merge_requirements(state: dict, extracted: dict) -> QuestionRequirements:
    """Apply explicit set/append/replace/remove edits, retaining unmentioned permissions."""
    current = requirements_from_state(state)
    if isinstance(canonical := extracted.get("_canonical_requirements"), dict):
        return _identify_constraints(QuestionRequirements.model_validate(canonical))
    updates = extracted.get("requirement_updates") or []
    data = current.model_dump(mode="json")
    for raw in updates:
        update = QuestionRequirementUpdate.model_validate(raw)
        changes = update.requirements.model_dump(mode="json", exclude_none=True)
        if update.constraint_ids:
            data["constraints"] = [row for row in data["constraints"]
                                   if row["id"] not in update.constraint_ids]
        for key, value in changes.items():
            if key == "scope" and update.action != "remove":
                value = value.strip()
                if not value:
                    continue
            if update.action == "remove":
                if isinstance(value, list) and value:
                    data[key] = [item for item in data.get(key) or [] if item not in value]
                else:
                    data[key] = QuestionRequirements().model_dump(mode="json")[key]
            elif update.action == "append" and key == "quotas":
                quotas = _append_quotas(
                    [RequirementQuota.model_validate(row) for row in data[key]],
                    update.requirements.quotas or [],
                )
                data[key] = [row.model_dump(mode="json", exclude_none=True) for row in quotas]
            elif update.action == "append" and isinstance(value, list):
                data[key] = [*(data.get(key) or []), *value]
                if key in ("allowed_types", "difficulties", "allowed_sources"):
                    data[key] = list(dict.fromkeys(data[key]))
            elif key == "constraints" and update.action in ("set", "replace"):
                replacements = {row["id"]: row for row in value if row.get("id")}
                retained = [replacements.pop(row["id"], row) for row in data[key]]
                data[key] = [*retained, *replacements.values(),
                             *(row for row in value if not row.get("id"))]
            else:
                data[key] = value
    if not updates:
        if isinstance(scope := extracted.get("scope"), str) and scope.strip():
            data["scope"] = scope.strip()
        for key in (
            "maximum_original_percent", "maximum_original_count", "detailed_analysis",
        ):
            if extracted.get(key) is not None:
                data[key] = extracted[key]
        if extracted.get("count") is not None:
            data["total_count"] = extracted["count"]
        if extracted.get("types"):
            incoming = requirements_from_state({"types": extracted["types"]})
            affected = {row.type for row in incoming.quotas}
            existing = list(current.quotas)
            action = extracted.get("types_action")
            if action == "replace":
                existing = [row for row in existing if row.type not in affected]
            if action == "append":
                combined = _append_quotas(existing, incoming.quotas)
            elif action == "replace":
                combined = [*existing, *incoming.quotas]
            else:
                combined = list(existing)
                for row in incoming.quotas:
                    peers = [prior for prior in combined if prior.type == row.type]
                    match = next((prior for prior in peers
                                  if prior.difficulty == row.difficulty), None)
                    if match is None and len(peers) == 1 and (
                        peers[0].difficulty is None or row.difficulty is None
                    ):
                        match = peers[0]
                    if match is None:
                        combined.append(row)
                    else:
                        index = combined.index(match)
                        changes = {key: value for key, value in row.model_dump().items()
                                   if value is not None}
                        if row.count is None and match.count is not None:
                            changes.pop("minimum", None)
                        combined[index] = match.model_copy(update=changes)
            data["quotas"] = [row.model_dump(mode="json") for row in combined]
            data["allowed_types"] = list(dict.fromkeys(
                row.type for row in combined if row.type is not None
            ))
        if extracted.get("difficulty") and not extracted.get("mixed_difficulty"):
            try:
                data["difficulties"] = [Difficulty(extracted["difficulty"])]
            except ValueError:
                pass  # Legacy aliases are normalized by slots before this seam.
        if extracted.get("_legacy_difficulties"):
            data["difficulties"] = extracted["_legacy_difficulties"]
        if extracted.get("types") and any(row.get("difficulty") for row in extracted["types"]):
            data["difficulties"] = None
        if extracted.get("constraints"):
            texts = {row["text"] for row in data["constraints"]}
            data["constraints"].extend({"id": "", "text": text}
                                       for text in extracted["constraints"] if text not in texts)
    # Source confirmations are authoritative even when the model submits structured edits.
    if extracted.get("source_mode") in ("original", "variant_data", "variant_context", "new"):
        data["allowed_sources"] = [extracted["source_mode"]]
    if extracted.get("allowed_sources"):
        data["allowed_sources"] = extracted["allowed_sources"]
    if extracted.get("require_parent") is not None:
        data["require_parent"] = extracted["require_parent"]
    for key in extracted.get("clear_original_limits") or []:
        if key in ("maximum_original_percent", "maximum_original_count"):
            data[key] = extracted.get(key)
    return _identify_constraints(QuestionRequirements.model_validate(data))


def material_ids(ctx: "ChatContext") -> tuple[str, str]:
    """Map only a fully unbound session to the attachment generation contract."""
    if ctx.session.bank_id is None and ctx.session.document_id is None:
        return "", ""
    return require_material(ctx.session)


def params_from_plan(
    state: dict, bank_id: str | None, document_id: str | None,
) -> tuple[GenerateParams, str]:
    """Build shared execution parameters without collapsing chapter quotas."""
    if bank_id is None and document_id is None:
        bank_id = document_id = ""
    if bank_id is None or document_id is None or bool(bank_id) != bool(document_id):
        raise ValueError("题库和文档必须成对提供")
    plan = validate_plan(QuestionPlan.model_validate(state["question_plan"]))
    req = plan.requirements
    counts: Counter[tuple[QuestionType, Difficulty]] = Counter()
    for row in plan.allocations:
        counts[row.type, row.difficulty] += row.count
    types = [TypeCount(type=kind, difficulty=level, count=min(100, count - start))
             for (kind, level), count in counts.items() for start in range(0, count, 100)]
    allowed: list[SourceMode] | None = req.allowed_sources
    if allowed is None and all(row.target_chapter is not None for row in plan.allocations):
        chapter_ids = dict.fromkeys(
            row.target_chapter.id for row in plan.allocations if row.target_chapter is not None
        )
        chapter_permissions: list[list[SourceMode]] = []
        for chapter_id in chapter_ids:
            explicit = [row.allowed_sources for row in req.chapter_sources
                        if row.target_chapter.id == chapter_id and row.allowed_sources is not None]
            if not explicit:
                break
            chapter_permissions.append([
                source for source in explicit[0] if all(source in other for other in explicit[1:])
            ])
        else:
            allowed = []
            for sources in chapter_permissions:
                for source in sources:
                    if source not in allowed:
                        allowed.append(source)
    if allowed is None and not any(row.allowed_sources for row in req.chapter_sources):
        allowed = ["variant_data", "variant_context", "new"]
    scope = req.scope.strip() or "、".join(chapter.title for chapter in req.chapters) or "全部章节"
    params = GenerateParams(
        kb_id=bank_id, doc_id=document_id, types=types, scope=scope,
        difficulty=plan.allocations[0].difficulty, allowed_sources=allowed,
        source_mode=allowed[0] if allowed else "variant_data",
        maximum_original_percent=req.maximum_original_percent,
        maximum_original_count=req.maximum_original_count,
        constraints=[item.text for item in req.constraints],
        detailed_analysis=req.detailed_analysis, require_parent=req.require_parent,
        original_version=plan.original_version, simplified_version=plan.simplified_version,
        source_version=plan.original_version, question_plan=plan,
    )
    if not allowed:
        params.model_fields_set.discard("source_mode")
    return params, scope


def continuing_chapter_plan(state: dict, bank_id: str, document_id: str) -> QuestionPlan | None:
    """Return the active plan whose chapter references depend on a pinned material version."""
    saved = prepare_planning_state(state).get("question_plan")
    if not isinstance(saved, dict):
        return None
    plan = QuestionPlan.model_validate(saved)
    if not plan.original_version or any(
        (item.bank_id, item.document_id) != (bank_id, document_id)
        for item in plan.temporary_chapters
    ):
        return None
    req = plan.requirements
    if (plan.temporary_chapters or req.all_chapters or req.chapters or req.chapter_sources
            or req.minimum_per_chapter is not None
            or any(quota.target_chapter is not None for quota in req.quotas)
            or any(row.target_chapter is not None for row in plan.allocations)):
        return plan
    return None


def attachment_catalog(text: str) -> list[ChapterReference]:
    """Use the generator's excerpt boundaries and bind chapter IDs to the exact material."""
    from app.services.rag.attachment_generation import _regions, generation_attachment_context

    probe = GenerateParams(kb_id="", doc_id="", types=[])
    titles = dict.fromkeys(
        region.section.split(" / ")[0] for region in _regions(text)
        if region.section and generation_attachment_context(probe, region.text)
    )
    digest = sha256(text.encode()).hexdigest()
    catalog = []
    for title in titles:
        identifier = sha256(f"{digest}\n{title}".encode()).hexdigest()[:24]
        chapter = ChapterReference(id=f"ch_{identifier}", title=title)
        catalog.append(chapter)
    return catalog


def prepare_planning_context(
    ctx: "ChatContext", *, force_catalog: bool = False, pinned_scope: "MaterialScope | None" = None,
) -> dict:
    """Pin versions and load a real chapter catalog before chapter planning."""
    from app.services.rag import chapter_material, material_retrieval
    def check() -> None:
        if ctx.cancel_check():
            raise GenerationCanceled()

    check()
    if ctx.check_access is not None:
        ctx.check_access()
    bank_id, document_id = material_ids(ctx)
    if not document_id:
        from app.services.rag.chat_attachment_context import AttachmentContext, declines_all_attachments

        context = ctx.attachment_context
        text = context.text if isinstance(context, AttachmentContext) else context
        if declines_all_attachments(ctx.message):
            text = ""
        chapters = attachment_catalog(text)
        check()
        return {
            "bank_id": "", "document_id": "", "catalog_loaded": True,
            "catalog": [item.model_dump() for item in chapters], "temporary_chapters": [],
            "catalog_complete": False, "catalog_issues": ["仅核验了附件摘录中的章节正文"],
            "requested_chapter_numbers": chapter_material.explicit_chapter_numbers(ctx.message),
            "original_version": "attachment:" + sha256(text.encode()).hexdigest() if text else None,
            "simplified_version": None,
        }
    pinned = pinned_scope or material_retrieval.pin_material(
        bank_id, document_id, user_id=ctx.user.id,
    )
    if (pinned.bank_id, pinned.document_id) != (ctx.session.bank_id, ctx.session.document_id):
        raise ValueError("固定教材不属于当前会话")
    previous = continuing_chapter_plan(ctx.slot_state, pinned.bank_id, pinned.document_id)
    if previous is not None and pinned_scope is None:
        pinned = material_retrieval.MaterialScope(
            pinned.bank_id, pinned.document_id, previous.original_version, previous.simplified_version,
        )
    check()
    facts = {"catalog": [], "catalog_complete": False, "catalog_loaded": False,
             "bank_id": pinned.bank_id, "document_id": pinned.document_id,
             "temporary_chapters": [],
             "original_version": pinned.original_version,
             "simplified_version": pinned.simplified_version}
    requirements = requirements_from_state(ctx.slot_state)
    prior_facts = ctx.slot_state.get("_planning_context") or {}
    prior_numbers = prior_facts.get("requested_chapter_numbers", []) if (
        prior_facts.get("document_id") == pinned.document_id
    ) else []
    requested = chapter_material.explicit_chapter_numbers(ctx.message)
    clauses = re.split(r"[。；;，,]", ctx.message.strip(), maxsplit=2)
    opening = clauses[0].strip()
    confirmation = clauses[1].strip() if opening in ("同意", "确认") and len(clauses) > 1 else opening
    changed_scope = "？" not in opening and "?" not in opening and (
        re.match(r"^(?:请|同意|确认)?(?:不再按章节?|改按[^，。；]{1,50}知识点)", opening)
        or (requested and re.match(r"^(?:请|同意|确认)?改(?:为)?按", opening))
        or (ctx.slot_state.get("planning_clarification") and confirmation == "就按你建议的范围")
    )
    if not changed_scope:
        requested = list(dict.fromkeys([
            *prior_numbers,
            *(n for ref in requirements.chapters
              for n in chapter_material.explicit_chapter_numbers(ref.title)),
            *requested,
        ]))
    whole_book = re.search(
        r"(?:按|覆盖|依据)(?:(?:当前|所选|选定的?)?(?:文档|资料|教材)的?)?"
        r"(?:全书|全部章节|所有章节|整本教材)", ctx.message,
    )
    if requested and not whole_book:
        facts["requested_chapter_numbers"] = requested
    needs_catalog = (force_catalog or requirements.all_chapters or requirements.chapters
                     or previous is not None
                     or isinstance(ctx.slot_state.get("chapter_requirements"), dict)
                     or re.search(r"每章|各章|逐章|全书|整[本份部]教材|全部章节|所有章节|第.+章|chapter",
                                  ctx.message, re.IGNORECASE))
    if not needs_catalog:
        return facts
    temporary = previous.temporary_chapters if previous is not None else []
    catalog, _materials = (
        chapter_material.load_snapshot(pinned, check, temporary_chapters=temporary)
        if temporary else chapter_material.load_snapshot(pinned, check)
    )
    return {
        **facts,
        "catalog": [{"id": chapter.id, "title": chapter.title} for chapter in catalog.chapters],
        "catalog_complete": catalog.complete, "catalog_loaded": True,
        "catalog_issues": list(catalog.issues),
        "temporary_chapters": [item.model_dump(mode="json") for item in temporary],
    }


def bind_requested_chapters(requirements: QuestionRequirements, facts: dict) -> QuestionRequirements:
    """Bind explicit chapter numbers to verified IDs before validating allocations."""
    from app.services.rag.chapter_material import matches_chapter_selector

    numbers = facts.get("requested_chapter_numbers", [])
    if not numbers:
        return requirements
    chapters = []
    for number in dict.fromkeys(numbers):
        matches = [row for row in facts["catalog"]
                   if matches_chapter_selector(row["title"], str(number))]
        if len(matches) != 1:
            raise ValueError(f"第{number}章的正文边界尚未唯一定位，请核验章界或请用户确认改范围")
        chapters.append(ChapterReference.model_validate(matches[0]))
    return requirements.model_copy(update={"chapters": chapters, "all_chapters": False})


def _submission_chapters(payload: dict) -> Iterator[dict]:
    """Yield every structured chapter reference in plans and requirement edits."""
    plan = payload.get("question_plan") or {}
    yield from plan.get("catalog") or []
    for allocation in plan.get("allocations", []):
        if chapter := allocation.get("target_chapter"):
            yield chapter
    edits = [update.get("requirements", {}) for update in payload.get("requirement_updates") or []]
    for requirements in [plan.get("requirements", {}), *edits]:
        yield from requirements.get("chapters") or []
        for field in ("quotas", "chapter_sources"):
            for row in requirements.get(field) or []:
                if chapter := row.get("target_chapter"):
                    yield chapter


def bind_planning_submission(
    requirements: QuestionRequest, facts: dict, check: Callable[[], None],
) -> tuple[QuestionRequest, dict]:
    """Resolve one submission against the pinned catalog before merging any requirements."""
    from app.services.rag import chapter_material, material_retrieval

    check()
    derived = deepcopy(facts)
    payload = requirements.model_dump(exclude_unset=True, exclude={"chapter_proposals"})
    references = list(_submission_chapters(payload))
    proposals = requirements.chapter_proposals or []
    plan = requirements.question_plan
    inherited = [TemporaryChapterRange.model_validate(row)
                 for row in facts.get("temporary_chapters", [])]
    if plan and any(item not in inherited for item in plan.temporary_chapters):
        raise ValueError("临时章节必须由本次提案绑定或沿用已冻结章界")
    needs_catalog = bool(references or proposals or plan and plan.requirements.all_chapters
                         or any(edit.requirements.all_chapters
                                for edit in requirements.requirement_updates or []))
    if not needs_catalog:
        return QuestionRequest.model_validate(payload), derived

    scope = material_retrieval.MaterialScope(
        facts.get("bank_id", ""), facts.get("document_id", ""),
        facts.get("original_version"), facts.get("simplified_version"),
    )
    if facts.get("document_id") == "" and (proposals or inherited):
        raise ValueError("独立附件只能使用已核验的附件章节")
    if not facts.get("catalog_loaded", bool(facts.get("catalog"))):
        base, _ = chapter_material.load_snapshot(scope, check, temporary_chapters=inherited)
        derived.update(catalog=[{"id": row.id, "title": row.title} for row in base.chapters],
                       catalog_complete=base.complete, catalog_issues=list(base.issues),
                       catalog_loaded=True)
    catalog = {row["id"]: ChapterReference.model_validate(row) for row in derived["catalog"]}
    aliases: dict[str, ChapterReference] = {}
    temporary = list(inherited)
    for proposal in proposals:
        check()
        if proposal.local_id in aliases or proposal.local_id in catalog:
            raise ValueError(f"重复章节标识：{proposal.local_id}")
        if any(chapter_material.matches_chapter_selector(ref.title, proposal.title)
               or chapter_material.matches_chapter_selector(proposal.title, ref.title)
               for ref in (*catalog.values(), *aliases.values())):
            raise ValueError(f"提案不能遮蔽已有章节：{proposal.title}")
        item = TemporaryChapterRange.model_validate({
            **proposal.model_dump(exclude={"local_id"}), "bank_id": scope.bank_id,
            "document_id": scope.document_id, "original_version": scope.original_version,
        })
        aliases[proposal.local_id] = item.reference
        temporary.append(item)
    if proposals:
        snapshot, _ = chapter_material.load_snapshot(scope, check, temporary_chapters=temporary)
        verified = {row.id: ChapterReference(id=row.id, title=row.title)
                    for row in snapshot.chapters}
        if any(verified.get(ref.id) != ref for ref in (*catalog.values(), *aliases.values())):
            raise ValueError("提案未能保留已核验章节或绑定全部临时章节")
        catalog = verified
        derived.update(catalog=[row.model_dump() for row in catalog.values()],
                       catalog_complete=False, catalog_issues=list(snapshot.issues),
                       temporary_chapters=[row.model_dump() for row in temporary],
                       catalog_loaded=True)
    for reference in references:
        resolved = aliases.get(reference["id"]) or catalog.get(reference["id"])
        if resolved is None or resolved.title != reference["title"]:
            raise ValueError(f"章节标识与名称未匹配当前目录或本次提案：{reference['id']}")
        reference.update(resolved.model_dump())
    check()
    return QuestionRequest.model_validate(payload), derived


def finalize_plan(
    state: dict, proposed: QuestionPlan | None = None, context: dict | None = None,
) -> QuestionPlan:
    """Bind model allocations to canonical requirements and server-owned material facts."""
    with trace_stage("planning.finalize") as details:
        requirements = requirements_from_state(state)
        facts = context or {}
        if proposed is not None:
            from app.services.rag import chapter_material, material_retrieval

            temporary = [TemporaryChapterRange.model_validate(row) for row in facts.get(
                "temporary_chapters", proposed.temporary_chapters,
            )]
            if context is not None and any(item not in temporary for item in proposed.temporary_chapters):
                raise ValueError("临时章节必须先通过定位工具注册")
            if temporary and facts.get("document_id") == "":
                raise ValueError("独立附件不能使用教材临时章节")
            if temporary:
                first = temporary[0]
                scope = material_retrieval.MaterialScope(
                    facts.get("bank_id", first.bank_id), facts.get("document_id", first.document_id),
                    facts.get("original_version", proposed.original_version),
                    facts.get("simplified_version", proposed.simplified_version),
                )
                catalog, _materials = chapter_material.load_snapshot(scope, temporary_chapters=temporary)
                facts = {**facts, "catalog": [{"id": row.id, "title": row.title}
                                              for row in catalog.chapters],
                         "catalog_complete": False, "catalog_issues": list(catalog.issues),
                         "temporary_chapters": [item.model_dump(mode="json") for item in temporary]}
        if isinstance(state.get("chapter_requirements"), dict):
            state = migrate_legacy_requirements(state, facts)
            requirements = requirements_from_state(state)
        requirements = bind_requested_chapters(requirements, facts)
        if conflicts := requirement_conflicts(
            requirements, [ChapterReference.model_validate(row) for row in facts.get(
                "catalog", proposed.catalog if proposed is not None else [],
            )],
        ):
            raise ValueError("；".join(conflicts))
        if proposed is not None:
            complete = facts.get("catalog_complete", proposed.catalog_complete)
            unresolved = []
            reason = proposed.reason
            if requirements.all_chapters and not complete:
                unresolved = list(facts.get("catalog_issues") or proposed.unresolved_scope or [
                    "其余正文章节和段落尚待定位",
                ])
                notice = "已定位范围出题，尚未确认全书覆盖"
                if notice not in reason:
                    reason = reason[:3950] + "。" + notice + "。"
            plan = QuestionPlan.model_validate({
                **proposed.model_dump(mode="json"),
                "requirements": requirements, "reason": reason, "unresolved_scope": unresolved,
                **{key: facts[key] for key in ("catalog", "catalog_complete", "original_version",
                                               "simplified_version", "temporary_chapters") if key in facts},
            })
            result = validate_plan(plan)
            details.update(count=result.total_count, allocation_count=len(result.allocations))
            return result
        if requirements.all_chapters or requirements.chapters:
            raise ValueError("需要根据已固定的真实目录形成逐章计划")
        quotas = list(requirements.quotas)
        if requirements.total_count is not None and len(quotas) == 1 and quotas[0].count is None:
            quotas = [quotas[0].model_copy(update={"count": requirements.total_count})]
        exact = [row for row in quotas if row.count is not None]
        if len(exact) != len(quotas):
            raise ValueError("请提交包含完整配额和安排理由的有限计划，未明确数量由规划模型安排")
        if not (exact and all(row.type is not None and (row.difficulty or requirements.difficulties)
                             for row in exact)):
            raise ValueError("请提交包含明确题量、题型、难度和安排理由的有限计划；未明确条件由规划模型安排")
        levels = requirements.difficulties or [row.difficulty for row in exact if row.difficulty]
        total = requirements.total_count or sum(row.count or 0 for row in exact)
        allocations = []
        if requirements.difficulty_weights:
            # Weighted partial requirements require an AI proposal to satisfy cross-cutting quotas.
            raise ValueError("请提交按最大余数法满足难度比例的有限计划")
        else:
            for quota in exact:
                quota_levels = [quota.difficulty] if quota.difficulty is not None else levels
                shares = largest_remainder(quota.count or 0, [1] * len(quota_levels))
                for level, count in zip(quota_levels, shares):
                    if count and quota.type is not None:
                        allocations.append(QuestionAllocation(
                            type=quota.type, difficulty=level, count=count,
                        ))
        if sum(row.count for row in allocations) != total:
            raise ValueError("明确总题量与各题型数量不一致，请修正计划")
        plan = QuestionPlan(
            requirements=requirements, allocations=allocations,
            reason="保留明确要求，未指定的题型、难度与题量由教学目标自动安排。",
            **{key: facts[key] for key in ("catalog", "catalog_complete", "original_version",
                                          "simplified_version") if key in facts},
        )
        result = validate_plan(plan)
        details.update(count=result.total_count, allocation_count=len(result.allocations))
        return result
