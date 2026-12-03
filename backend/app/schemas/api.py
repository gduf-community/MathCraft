"""出题、题目、收藏、对话的请求模型。"""
import base64
from binascii import Error as Base64Error
from collections import Counter
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.question import (
    Difficulty, ExistingQuestion, OriginalShortage, OriginalShortageChoice, Question,
    QuestionClassification, QuestionProvenance, QuestionType, SourceMode,
)


class TypeCountBody(BaseModel):
    type: str = Field(pattern="^(single|multiple|judge|blank|compute|essay)$")
    # 高压长任务：单题型上限放宽到 100，与 TypeCount 一致
    count: int = Field(ge=1, le=100)
    # 题型级难度；缺省回退整体 difficulty
    difficulty: Difficulty | None = None


def _new_generation_schema(schema: dict) -> None:
    """新建请求须显式选择来源，历史任务解析仍使用旧默认值。"""
    schema["required"].append("source_mode")
    schema["properties"]["source_mode"].pop("default", None)


class GenerateStartBody(BaseModel):
    model_config = ConfigDict(json_schema_extra=_new_generation_schema)

    request_id: UUID | None = None
    # 新前端使用 bank_id / document_id；旧前端仍可只传 kb_id / doc_id
    bank_id: str = Field(default="", max_length=40)
    document_id: str = Field(default="", max_length=40)
    types: list[TypeCountBody] = Field(min_length=1)
    difficulty: Difficulty = Difficulty.mid
    scope: str = Field(default="", max_length=512)
    source_mode: SourceMode = "variant_data"
    allow_knowledge_only: bool = Field(default=False, description="缺少母题时明确选择仅按知识点创新，可从变式切换为全新命题")
    original_shortage_choice: OriginalShortageChoice | None = None
    original_shortage_request_id: UUID | None = None
    existing_stems: list[str] = Field(default=[], max_length=200)
    existing_questions: list[ExistingQuestion] = Field(default_factory=list, max_length=200)
    doc_name: str = Field(default="", max_length=255)
    # 兼容旧前端的字段名
    kb_id: str | None = None
    doc_id: str | None = None


class GenerateTaskResponse(BaseModel):
    """可恢复的参数化任务标识。"""

    task_id: str


class GenerationReviewGroup(BaseModel):
    """Delivery and rejection counts for one requested type and tier."""

    type: QuestionType
    difficulty: Difficulty
    requested: int
    delivered: int
    missing: int
    rejections: dict[str, int]
    generation_events: dict[str, int]


class GenerationReviewStats(BaseModel):
    """生成审核的计数摘要。"""

    duplicates: int
    repaired: int
    regenerated: int
    solved: int
    groups: list[GenerationReviewGroup] | None = None

    @field_validator("groups")
    @classmethod
    def _merge_equivalent_groups(
        cls, groups: list[GenerationReviewGroup] | None,
    ) -> list[GenerationReviewGroup] | None:
        """Add the old high and top-tier quotas when both map to high."""
        if groups is None:
            return None
        by_tier: dict[tuple[QuestionType, Difficulty], GenerationReviewGroup] = {}
        for group in groups:
            key = (group.type, group.difficulty)
            if previous := by_tier.get(key):
                rejections = Counter(previous.rejections)
                rejections.update(group.rejections)
                events = Counter(previous.generation_events)
                events.update(group.generation_events)
                group = group.model_copy(update={
                    "requested": previous.requested + group.requested,
                    "delivered": previous.delivered + group.delivered,
                    "missing": previous.missing + group.missing,
                    "rejections": dict(rejections),
                    "generation_events": dict(events),
                })
            by_tier[key] = group
        return list(by_tier.values())


class GenerateSyncResult(BaseModel):
    """Opt-in audited result for the legacy synchronous endpoint."""

    questions: list[Question]
    review: GenerationReviewStats


class GenerationError(BaseModel):
    """脱敏任务错误及原题不足提示。"""

    message: str


class GenerationParentError(GenerationError):
    """Generation needs a parent or explicit permission to use knowledge points."""

    kind: Literal["parent_required"]


class GenerationConfirmationError(GenerationError):
    """原题数量不足时的结构化确认信息。"""

    kind: str
    available: int
    requested: int
    original_shortage: OriginalShortage | None = None
    original_shortage_request_id: UUID | None = None


class GenerateShortageDetail(GenerationConfirmationError):
    """Synchronous shortage and its confirmation reference."""

    code: Literal["NEED_CONFIRM"]


class GenerateShortageResponse(BaseModel):
    """Business error returned by synchronous original-question generation."""

    detail: GenerateShortageDetail


class GenerateProgressResponse(BaseModel):
    """业务状态和执行退出分别报告，done 代表两者均已结束。"""

    status: Literal["queued", "running", "canceling", "canceled", "done", "failed", "interrupted"]
    execution_finished: bool
    progress: int
    stage: str
    done: bool
    batch_id: str | None
    questions: list[Question]
    review: GenerationReviewStats | None
    error: GenerationConfirmationError | GenerationParentError | GenerationError | None


class GenerateCancellationResponse(GenerateProgressResponse):
    """取消后仍存在的本任务题目 ID，供清空覆盖部分删除批次。"""

    question_ids: list[str]


class QuestionUpdateBody(BaseModel):
    """手动编辑题目。提交完整题面、选项、答案和解析时必须附带更新时间。"""

    expected_updated_at: AwareDatetime | None = None
    type: str | None = Field(default=None, pattern="^(single|multiple|judge|blank|compute|essay)$")
    score: int | None = Field(default=None, ge=1, le=100)
    difficulty: Difficulty | None = None
    stem: str | None = Field(default=None, min_length=1)
    options: list[dict] | None = None
    answer: str | None = None
    analysis: str | None = None
    knowledge_point: str | None = Field(default=None, max_length=255)


class BatchDeleteBody(BaseModel):
    question_ids: list[str] = Field(min_length=1, max_length=200)


class FavoriteGroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class FavoriteGroupRenameBody(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class FavoriteAddBody(BaseModel):
    question_id: str = Field(min_length=1)
    group_id: str = Field(default="default", min_length=1)


class FavoriteMoveBody(BaseModel):
    group_id: str = Field(min_length=1)


class ChatSessionCreateBody(BaseModel):
    bank_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)


class ChatQuestionRevisionCreateBody(BaseModel):
    """以题目 ID 创建单题修订会话。"""

    question_id: str = Field(min_length=1, max_length=40)


class ChatQuestionRevisionVersionBody(BaseModel):
    """保存和放弃都须匹配当前预览版本。"""

    version: int = Field(ge=0)


class ChatQuestionRevisionSessionResponse(BaseModel):
    """新建修订会话及其原题来源。"""

    session_id: str
    bank_id: str
    document_id: str
    welcome: str


class ChatSessionSummaryResponse(BaseModel):
    """侧栏历史会话的展示字段。"""

    session_id: str
    title: str
    bank_id: str
    document_id: str
    document_name: str | None
    last_message_at: datetime | None
    created_at: datetime
    mode: Literal["generate", "creative", "qa", "data"] = Field(
        description="最近保存的会话模式。历史会话未保存模式时返回 generate。",
    )


class ChatSessionListResponse(BaseModel):
    """当前账号可访问的历史会话列表。"""

    items: list[ChatSessionSummaryResponse]


class ChatAttachmentResponse(BaseModel):
    """用户消息附件的下载元数据。"""

    id: str
    filename: str
    kind: Literal["document", "image"]
    mime_type: str
    size_bytes: int
    truncated: bool
    download_url: str


class ChatHistoryMessageResponse(BaseModel):
    """历史消息的持久化展示字段。"""

    id: str
    role: Literal["user", "assistant"]
    text: str
    batch_id: str | None
    created_at: datetime
    revision: "ChatQuestionRevision | None" = Field(default=None, exclude_if=lambda value: value is None)
    attachments: list[ChatAttachmentResponse] = Field(default_factory=list)
    original_shortage: OriginalShortage | None = Field(default=None, exclude_if=lambda v: v is None)


class ChatRetryableRequest(BaseModel):
    """已收录附件，仍可重试的对话请求。"""

    user_message_id: str
    request_id: UUID
    message: str


ChatMode = Literal["generate", "creative", "qa", "data"]


class ChatSourceClarification(BaseModel):
    """The current generation turn awaiting a source selection."""

    id: UUID
    choices: list[SourceMode]


class ChatSessionDetailResponse(BaseModel):
    """恢复会话时同时恢复服务端模式，避免发送时隐式切换。"""

    session_id: str
    bank_id: str
    document_id: str
    mode: ChatMode
    messages: list[ChatHistoryMessageResponse]
    revision: "ChatQuestionRevision | None" = Field(default=None, exclude_if=lambda value: value is None)
    retryable_requests: list[ChatRetryableRequest] = Field(default_factory=list)
    pending_confirmation: "ChatOperationPreview | None" = None
    pending_mode_switch: ChatMode | None = None
    mode_suggestion_id: UUID | None = None
    pending_source_clarification: ChatSourceClarification | None = None
    pending_original_shortage_message_id: str | None = None
    original_shortage: OriginalShortage | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )


class ChatMessageMetadata(BaseModel):
    """对话消息参数，可与 multipart 文件或已保存附件配合使用。"""

    request_id: UUID | None = None
    revision_version: int | None = Field(default=None, ge=0)
    retry_of: UUID | None = None
    source_clarification_id: UUID | None = None
    mode_suggestion_id: UUID | None = None
    source_mode: SourceMode | None = None
    message: str = Field(
        default="", max_length=2048, description="消息文本；发送附件、重试或回答取材追问时可为空",
    )
    existing_stems: list[str] = Field(default=[], max_length=200)
    existing_questions: list[ExistingQuestion] = Field(default_factory=list, max_length=200)
    # base64 data URL 图片，随消息一起传给多模态模型
    images: list[str] = Field(default=[], max_length=4)
    # 分段控制器当前模式：generate/creative/qa/data
    mode: str = Field(default="generate")
    # 前端切换模式后的告知消息：只更新会话模式，不执行任何业务流程
    switch_only: bool = False

    @field_validator("mode")
    @classmethod
    def normalize_mode(cls, value: str) -> str:
        return value if value in ("generate", "creative", "qa", "data") else "generate"

    @field_validator("images")
    @classmethod
    def validate_images(cls, value: list[str]) -> list[str]:
        """只接受常见图片格式的 data URL，单张解码后不超过 5MB。"""
        allowed = ("image/png", "image/jpeg", "image/webp")
        for item in value:
            header, _, payload = item.partition(",")
            if header not in tuple(f"data:{mime};base64" for mime in allowed) or not payload:
                raise ValueError("图片必须是 data URL 格式")
            mime = header.removeprefix("data:").split(";", 1)[0]
            if mime not in allowed:
                raise ValueError(f"不支持的图片格式 {mime}，只接受 PNG/JPEG/WebP")
            try:
                size = len(base64.b64decode(payload, validate=True))
            except (Base64Error, ValueError) as exc:
                raise ValueError("图片 base64 编码无效") from exc
            if size == 0:
                raise ValueError("图片内容不能为空")
            if size > 5 * 1024 * 1024:
                raise ValueError("单张图片不能超过 5MB")
        return value


class ChatMessageBody(ChatMessageMetadata):
    """旧版 JSON 发送入口所接受的对话消息。"""

    @model_validator(mode="after")
    def require_content(self) -> Self:
        """新 JSON 轮次必须包含正文或图片。"""
        if self.source_clarification_id is not None and (
            self.request_id is None or self.source_mode is None or self.message.strip()
            or self.images or self.retry_of or self.switch_only or self.mode_suggestion_id
            or self.revision_version is not None
        ):
            raise ValueError("取材确认需要请求标识、追问标识和单个来源选项")
        if self.mode_suggestion_id is not None and (
            self.request_id is None or not self.switch_only or self.retry_of or self.images
            or self.revision_version is not None or "mode" not in self.model_fields_set
        ):
            raise ValueError("接受模式建议需要请求标识、建议标识和目标模式")
        if not (self.message.strip() or self.images or self.retry_of
                or self.source_clarification_id or self.mode_suggestion_id):
            raise ValueError("请提供消息文本或图片")
        return self


class ChatOperationPreview(BaseModel):
    """已发布的操作确认预览。"""

    id: str
    action: Literal["delete", "update"]
    entity: str
    entity_label: str
    affected: int
    samples: list[str]
    explanation: str
    new_name: str | None = Field(default=None, description="改名时实际将写入的名称")


class ChatConfirmResponse(BaseModel):
    """首次决定和后续重放返回同一业务回执。"""

    reply: str
    done: Literal[True] = True
    accepted: bool = Field(description="首次提交的审批决定")


class ChatSavedQuestion(BaseModel):
    classification: QuestionClassification | None = None
    provenance: QuestionProvenance | None = None
    """题库中当前保存的对话题目。"""

    id: str
    type: QuestionType
    score: int
    difficulty: Difficulty
    difficulty_score: float
    difficulty_review: dict[str, object] | None
    stem: str
    options: list[dict[str, object]]
    answer: str
    analysis: str
    knowledge_point: str
    starred: bool
    favorite_group_id: str | None
    doc_name: str
    bank_id: str
    document_id: str
    batch_id: str
    created_at: datetime
    updated_at: AwareDatetime | None = None


class ChatQuestionRevision(BaseModel):
    """已发布的完整单题预览及会话内版本。"""

    version: int
    has_draft: bool
    question: ChatSavedQuestion
class ChatRequestError(BaseModel):
    """已记录的对话请求失败信息。"""

    code: str
    message: str


class ChatMessageResponse(BaseModel):
    """消息接口与状态查询共用的已发布回复。"""

    reply: str
    questions: list[ChatSavedQuestion | Question]
    done: bool
    batch_id: str | None
    slot_state: dict[str, object]
    original_shortage: OriginalShortage | None = None
    assistant_message_id: str | None = None
    mode_suggestion_id: UUID | None = None
    pending_source_clarification: ChatSourceClarification | None = None
    kind: Literal["reply", "mode_mismatch", "mode_confirm"]
    mode: Literal["generate", "creative", "qa", "data"]
    mode_changed: bool
    suggested_template: Literal["generate", "creative", "qa", "data", "none"] | None
    confirm: ChatOperationPreview | None
    revision: ChatQuestionRevision | None = Field(default=None, exclude_if=lambda value: value is None)
    user_message: ChatHistoryMessageResponse | None = None
    error: ChatRequestError | None = None


class ChatRequestResponse(BaseModel):
    """指定轮次的业务状态及执行退出事实。"""

    status: Literal["running", "canceled", "done", "failed", "interrupted"]
    execution_finished: bool
    batch_id: str | None
    result: ChatMessageResponse | None
    user_message: ChatHistoryMessageResponse | None = None
    error: ChatRequestError | None = None


class ChatConfirmBody(BaseModel):
    """数据管理高危操作的确认：接受执行 / 拒绝取消。"""

    confirm_id: str = Field(min_length=1, max_length=40)
    accepted: bool
