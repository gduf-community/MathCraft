"""领域模型：与前端 frontend/src/types/index.ts 的 Question 结构严格对齐。"""
import re
from enum import Enum
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.services.latex_utils import fix_delimiters

# 选项文本里常见的「A. xxx」前缀
_OPTION_PREFIX = re.compile(r"^([A-Ha-h])[.、．:：]\s*(.+)$")


def _as_dict(value) -> dict:
    """模型有时把蓝图、自检写成一段话，统一收成字典，避免整题被判为非法。"""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        return {"note": value.strip()} if value.strip() else {}
    if isinstance(value, list):
        return {"items": value}
    return {}


def _as_str_list(value) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    if isinstance(value, dict):
        return [f"{k}：{v}" for k, v in value.items()]
    return []


# 渲染层只解析美元定界符；模型偶发输出 \( \) 与 \[ \]，入库前统一改写
_INLINE_MATH = re.compile(r"\\\((.+?)\\\)", re.S)
_DISPLAY_MATH = re.compile(r"\\\[(.+?)\\\]", re.S)
_CODE_FENCE = re.compile(r"```(?:latex|tex|math)?\s*|\s*```")


def normalize_latex(text: str) -> str:
    """把其他 LaTeX 定界符统一成 $...$ / $$...$$，并剥掉 markdown 代码栅栏。"""
    if not text:
        return text
    if "```" in text:
        text = _CODE_FENCE.sub("", text)
    text = _DISPLAY_MATH.sub(lambda m: "$$" + m.group(1) + "$$", text)
    text = _INLINE_MATH.sub(lambda m: "$" + m.group(1) + "$", text)
    return fix_delimiters(text)


class QuestionType(str, Enum):
    single = "single"      # 选择题
    multiple = "multiple"  # 多选题
    judge = "judge"        # 判断题
    blank = "blank"        # 填空题
    compute = "compute"    # 计算题
    proof = "proof"        # 证明题
    essay = "essay"        # 简答题


LEGACY_HIGH_DIFFICULTY = "地狱"


class Difficulty(str, Enum):
    low = "低"
    mid = "中"
    high = "高"

    @classmethod
    def _missing_(cls, value: object) -> "Difficulty | None":
        """Read old persisted and requested values as the current high tier."""
        return cls.high if value == LEGACY_HIGH_DIFFICULTY else None


def normalize_difficulty(value: str) -> str:
    """Expose the current tier for historical rows without rewriting stored values."""
    return Difficulty.high.value if value == LEGACY_HIGH_DIFFICULTY else value


def difficulty_filter_values(value: str) -> tuple[str, ...]:
    """Include historical top-tier rows when querying the current high tier."""
    difficulty = normalize_difficulty(value)
    if difficulty == Difficulty.high.value:
        return difficulty, LEGACY_HIGH_DIFFICULTY
    return (difficulty,)


def normalize_review_difficulty(
    review: dict[str, object] | None,
) -> dict[str, object] | None:
    """Map the historical tier in saved review details to the current high tier."""
    if isinstance(review, dict) and review.get("tier") == LEGACY_HIGH_DIFFICULTY:
        return {**review, "tier": Difficulty.high.value}
    return review


class OptionItem(BaseModel):
    label: str
    text: str


class ExistingQuestion(BaseModel):
    """Question fields needed to compare an existing preview or saved question."""

    type: QuestionType
    stem: str = Field(min_length=1, max_length=8192)
    options: list[OptionItem] = Field(default_factory=list, max_length=8)


SourceMode = Literal["original", "variant_data", "variant_context", "new"]


class ChapterReference(BaseModel):
    """The document chapter a question is intended to assess."""

    id: str
    title: str


class _ChapterRangeEvidence(BaseModel):
    """Paragraph boundaries and evidence for a proposed chapter."""

    title: str = Field(min_length=1, max_length=200)
    start_paragraph: int = Field(ge=1, strict=True)
    end_paragraph: int = Field(ge=1, strict=True)
    start_anchor: str = Field(min_length=1, max_length=500)
    end_anchor: str = Field(min_length=1, max_length=500)
    basis: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_range(self) -> "_ChapterRangeEvidence":
        """Keep coordinates ordered and require meaningful locating evidence."""
        if self.end_paragraph < self.start_paragraph:
            raise ValueError("临时章节结束段落不能早于起始段落")
        if any(not value.strip() for value in (
            self.title, self.start_anchor, self.end_anchor, self.basis,
        )):
            raise ValueError("临时章节名称、锚点和范围依据不能为空")
        return self


class ChapterProposal(_ChapterRangeEvidence, extra="forbid"):
    """A missing chapter named locally within a single planning submission."""

    local_id: str = Field(pattern=r"^local_[A-Za-z0-9_-]+$", max_length=80)


class PdfCorrectionDeclaration(BaseModel, extra="forbid"):
    """A transcription proposal for evidence already viewed by the planner."""

    reference_id: str = Field(min_length=1, max_length=100)
    original_text: str = Field(min_length=1, max_length=12000)
    corrected_text: str = Field(min_length=1, max_length=12000)
    reason: str = Field(min_length=1, max_length=1000)


class TemporaryChapterRange(_ChapterRangeEvidence):
    """A provisional chapter located in one authorized, pinned original source."""

    bank_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    original_version: str = Field(min_length=1)

    @property
    def reference(self) -> ChapterReference:
        """Derive the same chapter identity from the same pinned paragraph range."""
        identity = "\n".join((self.bank_id, self.document_id, self.original_version,
                              str(self.start_paragraph), str(self.end_paragraph)))
        return ChapterReference(id="tmp_ch_" + sha256(identity.encode()).hexdigest()[:24],
                                title=self.title)


class RequirementConstraint(BaseModel):
    """An explicit instruction whose identity survives later edits."""

    id: str = ""
    text: str = Field(min_length=1, max_length=2000)


class DifficultyWeight(BaseModel):
    """A relative difficulty proportion, rounded by largest remainder."""

    difficulty: Difficulty
    weight: int = Field(gt=0, le=10000, strict=True)


class RequirementQuota(BaseModel):
    """An explicit exact count or minimum, scoped to matching questions."""

    target_chapter: ChapterReference | None = None
    type: QuestionType | None = None
    difficulty: Difficulty | None = None
    count: int | None = Field(default=None, ge=0, le=100, strict=True)
    minimum: int | None = Field(default=None, ge=0, le=100, strict=True)


class ChapterSourceRequirement(BaseModel):
    """Source permissions and original limits for one verified chapter."""

    target_chapter: ChapterReference
    allowed_sources: list[SourceMode] | None = Field(default=None, min_length=1)
    maximum_original_percent: int | None = Field(default=None, ge=0, le=100, strict=True)
    maximum_original_count: int | None = Field(default=None, ge=0, strict=True)


class QuestionRequirements(BaseModel):
    """Canonical user hard requirements, never populated from automatic quotas."""

    scope: str = ""
    all_chapters: bool = False
    chapters: list[ChapterReference] = Field(default_factory=list)
    total_count: int | None = Field(default=None, ge=1, le=10000, strict=True)
    minimum_per_chapter: int | None = Field(default=None, ge=1, le=100, strict=True)
    quotas: list[RequirementQuota] = Field(default_factory=list)
    allowed_types: list[QuestionType] | None = Field(default=None, min_length=1)
    difficulties: list[Difficulty] | None = Field(default=None, min_length=1)
    difficulty_weights: list[DifficultyWeight] = Field(default_factory=list)
    allowed_sources: list[SourceMode] | None = Field(default=None, min_length=1)
    require_parent: bool = False
    maximum_original_percent: int | None = Field(default=None, ge=0, le=100, strict=True)
    maximum_original_count: int | None = Field(default=None, ge=0, strict=True)
    chapter_sources: list[ChapterSourceRequirement] = Field(default_factory=list)
    constraints: list[RequirementConstraint] = Field(default_factory=list)
    detailed_analysis: bool = False


class QuestionRequirementsPatch(BaseModel):
    """Nullable edit fields survive strict SDK schemas without erasing omitted requirements."""

    scope: str | None = None
    all_chapters: bool | None = None
    chapters: list[ChapterReference] | None = None
    total_count: int | None = Field(default=None, ge=1, le=10000, strict=True)
    minimum_per_chapter: int | None = Field(default=None, ge=1, le=100, strict=True)
    quotas: list[RequirementQuota] | None = None
    allowed_types: list[QuestionType] | None = None
    difficulties: list[Difficulty] | None = None
    difficulty_weights: list[DifficultyWeight] | None = None
    allowed_sources: list[SourceMode] | None = None
    require_parent: bool | None = None
    maximum_original_percent: int | None = Field(default=None, ge=0, le=100, strict=True)
    maximum_original_count: int | None = Field(default=None, ge=0, strict=True)
    chapter_sources: list[ChapterSourceRequirement] | None = None
    constraints: list[RequirementConstraint] | None = None
    detailed_analysis: bool | None = None


class QuestionRequirementUpdate(BaseModel):
    """Change only explicitly supplied fields; remove text constraints by stable ID."""

    action: Literal["set", "append", "replace", "remove"] = "set"
    requirements: QuestionRequirementsPatch = Field(default_factory=QuestionRequirementsPatch)
    constraint_ids: list[str] = Field(default_factory=list)


class QuestionAllocation(BaseModel):
    """A finite execution quota, distinct from the user's hard requirements."""

    target_chapter: ChapterReference | None = None
    type: QuestionType
    difficulty: Difficulty
    count: int = Field(ge=1, le=100, strict=True)


class QuestionPlan(BaseModel):
    """A server-validated finite plan bound to published material versions."""

    requirements: QuestionRequirements
    allocations: list[QuestionAllocation] = Field(min_length=1, max_length=10000)
    reason: str = Field(min_length=1, max_length=4000)
    original_version: str | None = None
    simplified_version: str | None = None
    catalog: list[ChapterReference] = Field(default_factory=list)
    catalog_complete: bool = False
    temporary_chapters: list[TemporaryChapterRange] = Field(default_factory=list)
    unresolved_scope: list[str] = Field(default_factory=list)

    @property
    def total_count(self) -> int:
        """Return the actual finite quota total."""
        return sum(item.count for item in self.allocations)


QuestionClassification = Literal["original", "variant", "innovative"]
OriginalShortageChoice = Literal["original_only", "fill_with_variants"]


class QuestionProvenance(BaseModel):
    """Location of the material used to form this question."""

    source_role: Literal["original", "simplified"]
    document_id: str
    document_name: str = ""
    source_version: str | None = None
    chunk_ids: list[str]
    page: int | None = None
    section: str = ""
    paragraph: int | None = None
    question_number: str | None = None

    @model_validator(mode="after")
    def _require_original_location(self):
        if self.source_role == "original" and (
            self.page is None and not (self.section and self.paragraph is not None)
        ):
            raise ValueError("原文需要页码或章节与段落")
        return self


class OriginalPartialItem(BaseModel):
    """Identifying details for a complete or incomplete source exercise."""

    question_number: str | None = None
    excerpt: str
    provenance: QuestionProvenance | None = None
    reason: str | None = None


class OriginalAvailability(BaseModel):
    """Usable originals and exclusions for a requested type and difficulty."""

    type: QuestionType
    difficulty: Difficulty
    requested: int
    available: int
    reasons: dict[str, int]
    items: list[OriginalPartialItem]
    target_chapter: ChapterReference | None = None


class OriginalShortage(BaseModel):
    """Original sourcing results requiring an explicit user choice."""

    scope: str
    groups: list[OriginalAvailability]
    choices: tuple[OriginalShortageChoice, ...] = ("original_only", "fill_with_variants")


class Question(BaseModel):
    id: str = ""
    type: QuestionType
    score: int = Field(default=5, ge=1, le=100)
    difficulty: Difficulty = Difficulty.mid
    # 题干/选项/答案/解析中的公式一律用 $...$ 包裹的 LaTeX
    stem: str
    options: list[OptionItem] = []
    # 出题模型只命制题干：answer/analysis 由解题模型填充，中途态允许为空
    answer: str = ""
    analysis: str = ""
    knowledgePoint: str = ""
    # 命题阶段写下的蓝图、评分点与自检结果，用于审计与展示
    blueprint: dict = {}
    scoringPoints: list[str] = []
    selfCheck: dict = {}
    # 中间件盲评得到的加权总分（1~5），0 表示未评估
    difficultyScore: float = 0.0
    # 盲评明细：各维分、判定档、缺陷码与建议
    difficultyReview: dict = Field(
        default={}, description="四维审核明细，可含 judgeTotals 和 shadow 试行盲评。",
    )
    starred: bool = False
    docName: str = ""
    classification: QuestionClassification | None = None
    provenance: QuestionProvenance | None = None
    target_chapter: ChapterReference | None = None
    source_mode: SourceMode | None = None

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, data):
        """兼容模型输出的常见偏差：蓝图/自检写成字符串、选项写成字符串数组、定界符不统一。"""
        if not isinstance(data, dict):
            return data
        out = dict(data)
        for key in ("stem", "answer", "analysis"):
            if isinstance(out.get(key), str):
                out[key] = normalize_latex(out[key])
        for key in ("blueprint", "selfCheck", "difficultyReview"):
            if key in out:
                out[key] = _as_dict(out[key])
        if "difficultyReview" in out:
            out["difficultyReview"] = normalize_review_difficulty(out["difficultyReview"])
        if "scoringPoints" in out:
            out["scoringPoints"] = _as_str_list(out["scoringPoints"])
        options = out.get("options")
        if isinstance(options, list):
            fixed = []
            for index, item in enumerate(options):
                if isinstance(item, str):
                    label = "ABCDEFGH"[index] if index < 8 else str(index + 1)
                    text = normalize_latex(item.strip())
                    matched = _OPTION_PREFIX.match(text)
                    if matched:
                        label, text = matched.group(1).upper(), matched.group(2).strip()
                    fixed.append({"label": label, "text": text})
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    fixed.append({**item, "text": normalize_latex(item["text"])})
                elif isinstance(item, OptionItem):
                    fixed.append({"label": item.label, "text": normalize_latex(item.text)})
                else:
                    fixed.append(item)
            out["options"] = fixed
        return out


class TypeCount(BaseModel):
    type: QuestionType
    # 高压长任务：单题型上限放宽到 100，由规划层拆批执行
    count: int = Field(ge=1, le=100)
    # 题型级难度；None 时回退全局 params.difficulty
    difficulty: Difficulty | None = None


class RequestedType(BaseModel):
    """A legacy stated type whose omitted quota can be supplied by the finite plan."""

    type: QuestionType
    count: int | None = Field(default=None, ge=1, le=100)
    difficulty: str | None = None


class QuestionRequest(BaseModel):
    """Partial natural-language requirements shared by every generation scope."""

    types: list[RequestedType] | None = None
    types_action: Literal["append", "replace"] | None = None
    count: int | None = Field(default=None, ge=1, le=100)
    difficulty: str | None = None
    scope: str | None = None
    mixed_difficulty: bool | None = None
    image_note: str | None = None
    image_exercise: str | None = Field(default=None, max_length=8000)
    source_mode: Literal[
        "original", "variant_data", "variant_context", "new", "conflict"
    ] | None = None
    allowed_sources: list[SourceMode] | None = Field(default=None, min_length=1)
    require_parent: bool | None = None
    maximum_original_percent: int | None = Field(default=None, ge=0, le=100)
    maximum_original_count: int | None = Field(default=None, ge=0)
    clear_original_limits: list[Literal[
        "maximum_original_percent", "maximum_original_count"
    ]] | None = Field(
        default=None,
        description="仅本轮明确解除的原题上限；未提及或 null 保留旧值，同轮新数值优先。",
    )
    detailed_analysis: bool | None = None
    constraints: list[str] | None = None
    requirement_updates: list[QuestionRequirementUpdate] | None = None
    chapter_proposals: list[ChapterProposal] | None = Field(default=None, max_length=100)
    pdf_corrections: list[PdfCorrectionDeclaration] | None = Field(default=None, max_length=16)
    question_plan: QuestionPlan | None = None
    clarification: str | None = None
    clarification_reason: Literal[
        "conflicting_requirements", "material_missing", "scope_unresolved"
    ] | None = None
    clarification_requirement_refs: list[str] | None = Field(
        default=None, max_length=8,
        description="矛盾澄清引用的至少两项现存硬要求：规范字段名或文字约束稳定 id。",
    )
    task_action: Literal["continue", "new"] | None = None


class GenerateParams(BaseModel):
    kb_id: str
    doc_id: str
    types: list[TypeCount]
    difficulty: Difficulty = Difficulty.mid
    # original=书中原题 variant_data=改数据 variant_context=改背景 new=全新题
    source_mode: SourceMode = "variant_data"
    allowed_sources: list[SourceMode] | None = Field(default=None, min_length=1)
    maximum_original_percent: int | None = Field(default=None, ge=0, le=100)
    maximum_original_count: int | None = Field(default=None, ge=0)
    constraints: list[str] = Field(default_factory=list)
    allow_knowledge_only: bool = False
    require_parent: bool = False
    original_shortage_choice: OriginalShortageChoice | None = None
    source_version: str | None = None
    original_version: str | None = None
    simplified_version: str | None = None
    variants_only: bool = Field(default=False, exclude=True)
    original_refill: bool = Field(default=False, exclude=True)
    # 知识点或章节范围，用于检索与命题约束
    scope: str = ""
    # 已有预览题和旧客户端明确排除的题干
    existing_stems: list[str] = []
    existing_questions: list[ExistingQuestion] = Field(default_factory=list, exclude=True)
    refill_reasons: tuple[str, ...] = Field(default=(), exclude=True)
    detailed_analysis: bool = False
    target_chapter: ChapterReference | None = None
    question_plan: QuestionPlan | None = None

    @property
    def permits_knowledge_fallback(self) -> bool:
        """Allow topic-based innovation when the request permits it without a parent."""
        return (not self.variants_only and not self.require_parent
                and "new" in (self.allowed_sources or [self.source_mode]))

    @property
    def requires_variant(self) -> bool:
        """Enforce a chosen variant mode while retaining legacy implicit generation."""
        return self.variants_only or (
            self.source_mode in ("variant_data", "variant_context")
            and "source_mode" in self.model_fields_set
        )


class ChatRequestBody(BaseModel):
    kb_id: str
    doc_id: str
    message: str
    history: list[dict] = []
    slot_state: dict = {}
    existing_stems: list[str] = []
