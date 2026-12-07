"""Requirements and frozen execution plans for chapter-based question generation."""

from pydantic import BaseModel, Field

from app.schemas.question import ChapterReference, Difficulty, QuestionType, SourceMode


class ChapterTypeQuota(BaseModel):
    """A user-specified count for one question type in each selected chapter."""

    type: QuestionType
    count: int = Field(ge=1, le=100)
    exact: bool = True


class ChapterRequirements(BaseModel):
    """Explicit constraints extracted for each chapter in the selected scope."""

    chapters: list[str] | None = None
    minimum_per_chapter: int | None = Field(default=None, ge=1, le=100)
    maximum_original_percent: int | None = Field(default=None, ge=0, le=100)
    required_types: list[QuestionType] | None = None
    type_quotas: list[ChapterTypeQuota] | None = None
    detailed_analysis: bool | None = None
    allowed_sources: list[SourceMode] | None = Field(default=None, min_length=1)


class ChapterGroup(BaseModel):
    """One planned allocation for a chapter, type, difficulty and source."""

    chapter_id: str
    type: QuestionType
    difficulty: Difficulty
    source_mode: SourceMode
    count: int = Field(ge=1, le=100)


class ChapterAllocations(BaseModel):
    """Question allocations proposed by the planning model."""

    groups: list[ChapterGroup] = Field(min_length=1)


class ChapterPlan(ChapterAllocations):
    """The plan validated against the document snapshot and user requirements."""

    bank_id: str
    document_id: str
    original_version: str
    simplified_version: str | None
    chapters: list[ChapterReference]
    requirements: ChapterRequirements
