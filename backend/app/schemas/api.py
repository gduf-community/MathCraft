"""出题、题目、收藏、对话的请求模型。"""
import base64
from binascii import Error as Base64Error
from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from app.schemas.model_diagnostic import DiagnosticKind
from app.schemas.question import (
    ChapterReference, Difficulty, ExistingQuestion, OptionItem, OriginalShortage,
    OriginalShortageChoice, Question,
    QuestionClassification, QuestionProvenance, QuestionType, SourceMode,
)


class ChapterDeliveryItem(BaseModel):
    """Final delivery against the plan for one chapter."""

    chapter: ChapterReference
    requested: int
    delivered: int
    original: int
    missing_types: list[QuestionType]
    reasons: list[str]
    complete: bool


class ChapterDelivery(BaseModel):
    """Delivery report ordered by the selected document's chapters."""

    chapters: list[ChapterDeliveryItem]


class GenerationReviewGroup(BaseModel):
    """Delivery and rejection counts for one requested type and tier."""

    type: QuestionType
    difficulty: Difficulty
    requested: int
    delivered: int
    missing: int
    rejections: dict[str, int]
    generation_events: dict[str, int]
    target_chapter: ChapterReference | None = Field(default=None, exclude_if=lambda v: v is None)


class QuestionPlanAllocationSummary(BaseModel):
    """Read-only quota without material excerpts or internal review evidence."""

    target_chapter: ChapterReference | None = None
    type: QuestionType
    difficulty: Difficulty
    count: int = Field(ge=1)


class QuestionPlanSummary(BaseModel):
    """The validated plan displayed with a turn and restored with its session."""

    total_count: int = Field(ge=1)
    reason: str
    allocations: list[QuestionPlanAllocationSummary]


class QuestionUpdateBody(BaseModel):
    """手动编辑题目。提交完整题面、选项、答案和解析时必须附带更新时间。"""

    expected_updated_at: AwareDatetime | None = None
    type: str | None = Field(
        default=None, pattern="^(single|multiple|judge|blank|compute|proof|essay)$",
    )
    score: int | None = Field(default=None, ge=1, le=100)
    difficulty: Difficulty | None = None
    stem: str | None = Field(default=None, min_length=1)
    options: list[OptionItem] | None = None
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


ChatMode = Literal["generate", "creative", "qa", "data"]


class ChatSessionCreateBody(BaseModel):
    """数据会话和明确使用附件的会话可不绑定教材。"""

    bank_id: str | None = Field(default=None, min_length=1)
    document_id: str | None = Field(default=None, min_length=1)
    mode: ChatMode = "generate"
    source: Literal["attachment"] | None = None

    @model_validator(mode="after")
    def validate_material_binding(self) -> Self:
        """校验教材与附件入口互斥。"""
        if (self.bank_id is None) != (self.document_id is None):
            raise ValueError("题库和文档必须同时提供或同时省略")
        if self.source and (self.bank_id is not None or self.mode == "data"):
            raise ValueError("附件入口仅用于不绑定教材的出题或答疑会话")
        if self.mode != "data" and self.bank_id is None and not self.source:
            raise ValueError("当前模式必须提供题库和文档")
        return self


class ChatQuestionRevisionCreateBody(BaseModel):
    """以题目 ID 创建单题修订会话。"""

    question_id: str = Field(min_length=1, max_length=40)


class ChatQuestionRevisionVersionBody(BaseModel):
    """保存和放弃都须匹配当前预览版本。"""

    version: int = Field(ge=0)


class ChatQuestionRevisionSessionResponse(BaseModel):
    """新建修订会话及其原题来源。"""

    session_id: str
    bank_id: str | None
    document_id: str | None
    welcome: str


class ChatSessionSummaryResponse(BaseModel):
    """侧栏历史会话的展示字段。"""

    session_id: str
    title: str
    bank_id: str | None
    document_id: str | None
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
    chapter_delivery: ChapterDelivery | None = Field(default=None, exclude_if=lambda v: v is None)
    mode: Literal["data"] | None = Field(default=None, exclude_if=lambda v: v is None)
    data_receipt: "ChatApprovalReceipt | None" = Field(default=None, exclude_if=lambda v: v is None)


class ChatRetryableRequest(BaseModel):
    """已收录附件，仍可重试的对话请求。"""

    user_message_id: str
    request_id: UUID
    message: str


class ChatSourceClarification(BaseModel):
    """The current generation turn awaiting a source selection."""

    id: UUID
    choices: list[SourceMode]


class ChatSessionDetailResponse(BaseModel):
    """恢复会话时同时恢复服务端模式，避免发送时隐式切换。"""

    session_id: str
    bank_id: str | None
    document_id: str | None
    mode: ChatMode
    messages: list[ChatHistoryMessageResponse]
    question_plan: QuestionPlanSummary | None = Field(default=None, exclude_if=lambda v: v is None)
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


class ChatOriginalShortageConfirmation(BaseModel):
    """绑定到待确认助手消息的原题缺额选择。"""

    message_id: str = Field(min_length=1, max_length=40)
    choice: OriginalShortageChoice


class ChatMessageMetadata(BaseModel):
    """对话消息参数，可与 multipart 文件或已保存附件配合使用。"""

    request_id: UUID | None = None
    revision_version: int | None = Field(default=None, ge=0)
    retry_of: UUID | None = None
    source_clarification_id: UUID | None = None
    original_shortage_confirmation: ChatOriginalShortageConfirmation | None = None
    mode_suggestion_id: UUID | None = None
    source_mode: SourceMode | None = Field(
        default=None, deprecated=True,
        description="仅兼容绑定 source_clarification_id 的旧确认；普通消息不接受来源覆盖",
    )
    message: str = Field(
        default="", max_length=2048, description="消息文本；发送附件、重试或提交结构化确认时可为空",
    )
    existing_stems: list[str] = Field(default=[], max_length=200)
    existing_questions: list[ExistingQuestion] = Field(default_factory=list, max_length=200)
    # base64 data URL 图片，随消息一起传给多模态模型
    images: list[str] = Field(default=[], max_length=4)
    # 分段控制器当前模式：generate/creative/qa/data
    mode: str = Field(default="generate")
    # 前端切换模式后的告知消息：只更新会话模式，不执行任何业务流程
    switch_only: bool = False

    @model_validator(mode="before")
    @classmethod
    def discard_implicit_source_override(cls, value: object) -> object:
        """Ignore stale client dropdowns while accepting explicitly bound legacy decisions."""
        if isinstance(value, dict) and not value.get("source_clarification_id"):
            return {**value, "source_mode": None}
        return value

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
        """新 JSON 轮次必须包含消息内容、重试标识或结构化动作。"""
        if self.original_shortage_confirmation is not None and (
            self.request_id is None or self.message.strip() or self.images or self.retry_of
            or self.switch_only or self.source_mode is not None or self.source_clarification_id
            or self.mode_suggestion_id or self.revision_version is not None
        ):
            raise ValueError("原题缺额确认需要请求标识、卡片消息标识和单个选择")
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
                or self.source_clarification_id or self.mode_suggestion_id
                or self.original_shortage_confirmation):
            raise ValueError("请提供消息文本或图片")
        return self


class ChatOperationTarget(BaseModel):
    """The exact record and preconditions shown before a data mutation."""

    id: str = Field(min_length=1, max_length=40)
    expected_name: str
    version: str = Field(min_length=1, max_length=128)
    new_name: str | None = Field(default=None, min_length=1, max_length=128)


class ChatOperationPreview(BaseModel):
    """已发布的操作确认预览。"""

    id: str
    action: Literal["delete", "update"]
    operation: Literal["remove_record", "delete_paper", "remove_favorite", "rename_paper"] | None = None
    entity: str
    entity_label: str
    affected: int
    samples: list[str]
    explanation: str
    new_name: str | None = Field(default=None, description="改名时实际将写入的名称")
    targets: list[ChatOperationTarget] = Field(default_factory=list)
    task_id: str | None = None
    session_id: str | None = None
    expires_at: datetime | None = None


class ChatConfirmResponse(BaseModel):
    """首次决定和后续重放返回同一业务回执。"""

    reply: str
    done: Literal[True] = True
    accepted: bool = Field(description="首次提交的审批决定")
    confirm_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    task_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    session_id: str | None = Field(default=None, exclude_if=lambda v: v is None)
    targets: list[ChatOperationTarget] | None = Field(default=None, exclude_if=lambda v: v is None)
    operation: Literal["remove_record", "delete_paper", "remove_favorite", "rename_paper"] | None = None
    explanation: str = ""


class ChatApprovalReceipt(BaseModel):
    """Read-only view of the original task's pending or committed decision."""

    confirm_id: str
    task_id: str | None
    session_id: str
    targets: list[ChatOperationTarget]
    reply: str
    done: bool
    accepted: bool | None
    status: Literal["pending", "accepted", "rejected", "expired"]
    expires_at: datetime
    operation: Literal["remove_record", "delete_paper", "remove_favorite", "rename_paper"] | None = None
    explanation: str = ""


class ChatSavedQuestion(BaseModel):
    classification: QuestionClassification | None = None
    provenance: QuestionProvenance | None = None
    """题库中当前保存的对话题目。"""

    id: str
    type: QuestionType
    score: int
    difficulty: Difficulty
    difficulty_score: float
    difficulty_review: dict[str, object] | None = Field(
        description="四维审核明细，可含 judgeTotals 和 shadow 试行盲评。",
    )
    stem: str
    options: list[dict[str, object]]
    answer: str
    analysis: str
    knowledge_point: str
    starred: bool
    favorite_group_id: str | None
    doc_name: str
    bank_id: str | None
    document_id: str | None
    batch_id: str
    created_at: datetime
    updated_at: AwareDatetime | None = None
    target_chapter: ChapterReference | None = Field(default=None, exclude_if=lambda v: v is None)
    source_mode: SourceMode | None = Field(default=None, exclude_if=lambda v: v is None)


class LatestGenerationBatch(BaseModel):
    """The latest visible batch and its saved questions, or an empty result."""

    batch_id: str | None
    questions: list[ChatSavedQuestion]
    chapter_delivery: ChapterDelivery | None = Field(default=None, exclude_if=lambda v: v is None)


class ChatQuestionRevision(BaseModel):
    """已发布的完整单题预览及会话内版本。"""

    version: int
    has_draft: bool
    question: ChatSavedQuestion
class ChatRequestError(BaseModel):
    """已记录的对话请求失败信息。"""

    code: str
    message: str
    model_error_kind: DiagnosticKind | None = Field(default=None, exclude_if=lambda v: v is None)


DeliveryStatus = Literal["complete", "partial", "budget_exhausted", "waiting_input", "failed"]


class ChatMessageResponse(BaseModel):
    """消息接口与状态查询共用的已发布回复。"""

    reply: str
    questions: list[ChatSavedQuestion | Question]
    done: bool
    delivery_status: DeliveryStatus | None = Field(default=None, exclude_if=lambda v: v is None)
    delivery_reason: str | None = None
    batch_id: str | None
    slot_state: dict[str, object]
    question_plan: QuestionPlanSummary | None = Field(default=None, exclude_if=lambda v: v is None)
    original_shortage: OriginalShortage | None = None
    chapter_delivery: ChapterDelivery | None = Field(default=None, exclude_if=lambda v: v is None)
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
