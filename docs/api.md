# MathCraft API

本文件由根目录 `openapi.json` 自动生成；运行时契约以 `/openapi.json` 和 `/docs` 为准。

后端入口为 `app.main:app`，示例地址 `http://127.0.0.1:8000`。除健康检查及公开认证流程外，受保护 HTTP 接口使用 `Authorization: Bearer <access_token>`；刷新要求 HttpOnly Cookie、可信 Origin 和 `X-CSRF-Token`；退出另外要求本标签的 `Authorization`，仅撤销该访问令牌绑定的会话，不清除其他会话的共享 Cookie。

认证、资料字段、错误响应以 OpenAPI schema 为准，不再使用历史单用户设置接口。完整认证与迁移约定见 [用户系统实施规格](implementation/用户系统实施规格.md) 和[认证设计](requirements/用户系统功能规格.md)。

模型凭据使用 `/api/users/me/model-settings`，知识库资料使用 `/api/banks`；旧 `/api/settings` 与 `/api/knowledge-bases` 不属于当前后端契约。平台模型与检索通过管理员专用 `/api/admin/rag-settings` 维护；嵌入模型或地址变更先保存待应用值，另行提交重建后才切换，使用方法见 [设置拆分与保存反馈设计](design/设置拆分与保存反馈设计.md)。配置优先级、保存与测试规则见 [模型配置与入库流程](design/模型配置来源与普通知识库流程.md)，权限、完成情况及验收边界见 [知识库模块说明](design/知识库模块说明.md) 和[扫描 PDF 策略](design/扫描PDF云端OCR策略.md)。

个人 DeepSeek 连接测试与出题任务进度仅返回固定脱敏错误提示。个人模型设置的 `mineru_using_default` 仅在未配置个人 Token 且服务端默认 Token 存在时为真，不代表凭据已通过鉴权；两者均缺失时连接测试返回 `400 MINERU_TOKEN_MISSING`，不发起外部请求。检索使用文档已发布的内容来源，`hybrid` 只融合向量与稀疏结果，`hybrid_rerank` 另行调用重排。修复与验收记录见[设置设计](design/设置拆分与保存反馈设计.md#模型配置与检索审查修复2026-11-14)。

删除资料或题库时，SQLite 写锁有限重试耗尽返回 `503 DATABASE_BUSY`；向量存储故障返回 `503 VECTOR_STORE_UNAVAILABLE`。登记持久删除意图后资源进入 `deleting`，登记意图后的向量故障仍可能返回 `503 VECTOR_STORE_UNAVAILABLE`；文件等后续清理未完成返回 `503 DELETION_PENDING`。两者均保留恢复记录，可重试并在启动时恢复；完整清理才返回 204。失败状态或零切片计数不能作为跳过向量清理的依据。试卷关闭、历史作答保留、任务持久化与删除边界见[数据一致性与故障恢复设计](design/数据一致性与故障恢复设计.md)。

单 worker 启动恢复将未完成的持久任务及运行中的会话标为 `interrupted`，同一事务将对应仍为 `accepted`/`running` 的台账标为 `unknown`，错误码为 `EXECUTION_INTERRUPTED`；无持久任务或会话关联的历史台账不被扫描。

聊天工作台提供出题、知识答疑和数据管理三个入口。新出题会话使用 `generate`，历史 `creative` 会话可在同一出题模式续聊。本轮取材选择与文字要求冲突时返回 `done=false` 和空题目列表，保留题型、数量和难度。用户可用文字回复，也可仅发送包含新 `request_id`、`source_clarification_id` 和 `source_mode` 的 JSON。`pending_source_clarification` 提供追问 `id` 和可选来源 `choices`，会话详情提供当前追问，消息响应和请求状态的 `result` 提供该轮回复。已处理或替换的追问返回 `409 CHAT_SOURCE_CLARIFICATION_STALE`。`GET /api/chat/sessions` 的 `items[].mode` 返回最近保存的会话模式，取值与会话详情一致。`POST /api/chat/sessions/{session_id}/messages` 接受 JSON 和 `multipart/form-data`。上传附件时，`payload` 是包含 `request_id` 的 JSON 字符串，按发送顺序重复 `files` 字段。支持 PDF、DOCX、Markdown、PNG、JPEG 和 WebP。每条消息最多 4 个附件，单张图片最多 5 MiB，单个文档最多 20 MiB，合计最多 25 MiB。旧版 JSON 图片按 Base64 解码后的字节计量。发送响应和请求状态中的 `user_message` 表示消息已收录。收录后执行失败或中断时，可用新 `request_id` 与原请求 ID `retry_of` 提交 JSON 重试。会话详情的 `retryable_requests` 可恢复重试入口。会话详情的 `pending_confirmation` 返回当前会话仍有效的待确认操作。改名预览的 `new_name` 取自冻结快照。确认接口返回 `reply`、`done` 和实际提交的 `accepted`，重放返回已提交的首次决定回执。会话详情的 `pending_mode_switch` 和 `mode_suggestion_id` 提供当前建议的模式和标识。消息响应和请求状态的 `result` 通过 `suggested_template` 和 `mode_suggestion_id` 返回该轮建议。接受建议时提交新 `request_id`、`switch_only=true`、建议标识 `mode_suggestion_id` 和目标 `mode`，服务端按原消息正文和附件继续处理。已处理、已替换或目标模式不符时返回 `409 CHAT_MODE_SUGGESTION_STALE`。收到以上 409 后可重新读取会话详情获取当前状态。会话详情的 `messages[].attachments` 记录文件名、媒体类型、字节数、提取截断状态和认证下载路径。旧消息返回空数组。历史会话未保存模式时返回 `generate`。对话消息携带 request_id 时可按轮次暂停与查询结果；参数化异步出题支持 request_id 幂等受理、按任务取消及执行退出确认；取消中仍占用生成门禁，一键清空的完整语义见[快速出题取消与清空](implementation/快速出题取消与清空.md)。单题修订会话使用题目 ID 建立绑定，消息需携带 request_id 和 revision_version。文档附件通过普通对话上传。单题修订保留现有 JSON 图片接口。会话详情返回当前 revision，各轮结果保留当时的预览。保存原题与放弃草稿需提交当前 version，版本或原题冲突返回 409。已保存的题目返回 `updated_at`。手动编辑提交完整题卡时要求读取时的 `expected_updated_at`，缺少该值返回 `428 QUESTION_UPDATE_VERSION_REQUIRED`。题目已更新时返回 `409 QUESTION_UPDATE_CONFLICT`，局部更新可单独提交要修改的字段。参见[单题对话修订设计](design/单题对话修订设计.md)。图片与数据操作确认的契约和边界见[智能体对话与任务设计](design/对话四模式与主线整合.md)。

扫描件的简化稿和原文段落分别发布。文档接口返回 `simplified_status` 和 `original_status`，检索请求通过 `source` 选择来源，下载可通过同名参数选择文件。出题请求须指定 `source_mode`，结果提供 `classification` 和 `provenance`。聊天与参数出题均支持 `original`、`variant_data`、`variant_context`、`new`。变式与全新命题使用完整母题，简化稿辅助检索。缺母题时同步接口返回 422 PARENT_REQUIRED，任务轮询返回 `error.kind=parent_required`。调整范围或明确同意 `allow_knowledge_only=true` 后可重新提交，聊天可补充完整的附件题面或清晰的母题截图。变式须通过与母题的关系核验。原题不足时，同步请求返回 HTTP 422，缺额位于 `detail.original_shortage`，异步轮询使用 `error.original_shortage`，对话使用顶层 `original_shortage`。参数化确认携带 `original_shortage_choice` 和服务端返回的 `original_shortage_request_id`，异步确认使用新的 `request_id`。会话详情通过消息 ID 恢复对应确认卡。

参数化出题完成后，轮询响应的 `review.groups` 按题型和目标难度汇总交付与缺额。对话和参数化出题的难度统一为低、中、高。旧值「地狱」按高档兼容，题目和收藏的高档筛选也包含历史地狱档题目。旧同步出题默认返回题目数组，设置 `include_review=true` 时返回 `questions` 与 `review`。候选题拦截按题计数，候选产出不足或来源及调用失败按生成事件计数。对话消息和参数化出题可通过 `existing_questions` 提交最多 200 道已展示题目，每项含 `type`、`stem` 和可选的有序 `options`。旧字段 `existing_stems` 继续接受明确排除的题干。参见[出题审核设计](design/出题审核中间件设计.md)。

运维 V2 提供管理员只读概览、运行列表及基本详情，响应 `schema_version` 为 `v2`。查询仅投影正式 SQL 台账，支持受理时间、账号、入口、状态及会话／任务／批次筛选，列表使用 `limit`/`offset`；未知与空值保留，不返回正文或质量结论。`from`/`to` 只接受带时区的 ISO 8601 字符串；数字时间戳、无效日期及 UTC 范围溢出返回 `422 VALIDATION_ERROR`。SQLAlchemy Enum 结果解码失败返回 `503 OPS_DATA_UNAVAILABLE`，不回显内部值或 SQL。`error_code` 仅展示已确认的 RunErrorCode 安全分类；未知值显示 `UNKNOWN`，无错误保留 `null`，旧分类和自由文本不直接透传。正式模型、增量迁移和两类出题入口已在 V2 分支与查询层整合；部署须先核验并升级迁移，表缺失、契约不兼容或读取失败返回 `503 OPS_DATA_UNAVAILABLE`，不回退合成数据。前端 V2 适配及隔离页面联调已完成，合并后及部署仍需验收。完整字段、错误和交接边界见[运维查询 V2 接口与查询设计](design/运维查询V2接口与查询设计.md)，职责见[三人分工](implementation/运维后台三人实施分工方案.md)。依赖监测、告警、质量统计、复杂清理、自监控和正文审计不属于当前接口范围。

出题执行的阶段元数据由 `app.services.run_events` 写入标准错误流。离线评估使用独立数据集及 `eval` extra。运维查询仍读取 SQL 台账。参见[运行事件与离线评估设计](design/运行事件与离线评估设计.md)。

## admin

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/admin/accounts` | List Accounts |
| `POST` | `/api/admin/accounts` | Create Account |
| `PATCH` | `/api/admin/accounts/{user_id}` | Update Account |
| `POST` | `/api/admin/accounts/{user_id}/disable` | Disable Account |
| `POST` | `/api/admin/accounts/{user_id}/reset-password` | Reset Password |
| `POST` | `/api/admin/accounts/{user_id}/restore` | Restore Account |
| `GET` | `/api/admin/llm-settings` | Read Llm Settings |
| `PUT` | `/api/admin/llm-settings` | Save Llm Settings |
| `GET` | `/api/admin/overview` | Overview |
| `GET` | `/api/admin/rag-settings` | Read Settings |
| `PUT` | `/api/admin/rag-settings` | Save Settings |
| `POST` | `/api/admin/rag-settings/rebuild` | Rebuild |
| `POST` | `/api/admin/rag-settings/test` | Test Service |

## admin-ops

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/admin/ops/overview` | 查询运行概览 |
| `GET` | `/api/admin/ops/runs` | 查询运行列表 |
| `GET` | `/api/admin/ops/runs/{run_id}` | 查询运行基本详情 |

## attempts

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/attempts/{attempt_id}/review` | Review Attempt |
| `POST` | `/api/attempts/{attempt_id}/submit` | Submit Attempt |
| `GET` | `/api/papers/{paper_id}/attempt` | Get Attempt |
| `POST` | `/api/papers/{paper_id}/attempts` | Start Attempt |

## auth

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/auth/config` | Auth Config |
| `POST` | `/api/auth/email-code` | Email Code |
| `POST` | `/api/auth/login/account` | Login Account |
| `POST` | `/api/auth/login/email` | Login Email |
| `POST` | `/api/auth/logout` | Logout |
| `GET` | `/api/auth/me` | Me |
| `PUT` | `/api/auth/password` | Change Password |
| `POST` | `/api/auth/password/reset` | Reset Password |
| `POST` | `/api/auth/refresh` | Refresh |

## banks

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/banks` | List Banks |
| `POST` | `/api/banks` | Create Bank |
| `POST` | `/api/banks/join` | Join Bank By Code |
| `POST` | `/api/banks/with-document` | Create Bank With Document |
| `DELETE` | `/api/banks/{bank_id}` | Delete Bank |
| `GET` | `/api/banks/{bank_id}` | Get Bank |
| `PUT` | `/api/banks/{bank_id}` | Update Bank |
| `GET` | `/api/banks/{bank_id}/members` | List Members |
| `POST` | `/api/banks/{bank_id}/members` | Add Member |
| `DELETE` | `/api/banks/{bank_id}/members/{member_id}` | Remove Member |
| `PUT` | `/api/banks/{bank_id}/members/{member_id}/role` | Set Member Role |
| `POST` | `/api/banks/{bank_id}/quit` | Quit Bank |
| `POST` | `/api/banks/{bank_id}/transfer` | Transfer Bank |

## documents

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/banks/{bank_id}/documents` | List Documents |
| `POST` | `/api/banks/{bank_id}/documents` | Upload Document |
| `DELETE` | `/api/banks/{bank_id}/documents/{document_id}` | Delete Document |
| `GET` | `/api/banks/{bank_id}/documents/{document_id}` | Get Document Status |
| `GET` | `/api/banks/{bank_id}/documents/{document_id}/download` | Download Document |
| `POST` | `/api/banks/{bank_id}/documents/{document_id}/reprocess` | Reprocess Document |
| `POST` | `/api/banks/{bank_id}/search` | Search Bank |

## chat

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/chat/sessions` | List Sessions |
| `POST` | `/api/chat/sessions` | Create Session |
| `POST` | `/api/chat/sessions/question-revision` | Create Question Revision Session |
| `DELETE` | `/api/chat/sessions/{session_id}` | Delete Session |
| `GET` | `/api/chat/sessions/{session_id}` | Get Session |
| `GET` | `/api/chat/sessions/{session_id}/attachments/{attachment_id}` | Download Attachment |
| `POST` | `/api/chat/sessions/{session_id}/cancel` | Cancel Generation |
| `POST` | `/api/chat/sessions/{session_id}/confirm` | Confirm Operation |
| `POST` | `/api/chat/sessions/{session_id}/messages` | 发送对话消息、确认取材或接受模式建议 |
| `GET` | `/api/chat/sessions/{session_id}/progress` | Read Generation Progress |
| `POST` | `/api/chat/sessions/{session_id}/question-revision/discard` | Discard Question Revision |
| `POST` | `/api/chat/sessions/{session_id}/question-revision/save` | Save Question Revision |
| `GET` | `/api/chat/sessions/{session_id}/requests/{request_id}` | Read Chat Request |

## export

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/export/docx` | Export Docx |

## favorites

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/favorite-groups` | List Groups |
| `POST` | `/api/favorite-groups` | Create Group |
| `DELETE` | `/api/favorite-groups/{group_id}` | Delete Group |
| `PUT` | `/api/favorite-groups/{group_id}` | Rename Group |
| `GET` | `/api/favorites` | List Favorites |
| `POST` | `/api/favorites` | Add Favorite |
| `DELETE` | `/api/favorites/{question_id}` | Remove Favorite |
| `PUT` | `/api/favorites/{question_id}` | Move Favorite |

## generate

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/generate` | Generate Sync |
| `GET` | `/api/generate/batches/latest` | Latest Batch |
| `POST` | `/api/generate/cancel/{task_id}` | Cancel Generation Task |
| `GET` | `/api/generate/progress/{task_id}` | Get Progress |
| `GET` | `/api/generate/requests/{request_id}` | Find Generation Request |
| `POST` | `/api/generate/start` | Start Generation |

## health

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/health` | Health |

## notifications

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/notifications` | List Notifications |
| `POST` | `/api/notifications/read` | Mark Notifications Read |
| `DELETE` | `/api/notifications/{notification_id}` | Delete Notification |

## papers

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/papers` | List Papers |
| `POST` | `/api/papers` | Create Paper |
| `POST` | `/api/papers/batch-delete` | Batch Delete |
| `DELETE` | `/api/papers/{paper_id}` | Delete Paper |
| `GET` | `/api/papers/{paper_id}` | Get Paper |
| `PUT` | `/api/papers/{paper_id}` | Update Paper |
| `POST` | `/api/papers/{paper_id}/close` | Close Paper |
| `DELETE` | `/api/papers/{paper_id}/publications/{space_id}` | Remove Publication |
| `POST` | `/api/papers/{paper_id}/publications/{space_id}/resume` | Resume Publication |
| `POST` | `/api/papers/{paper_id}/publications/{space_id}/stop` | Stop Publication |
| `POST` | `/api/papers/{paper_id}/publications/{space_id}/urge` | Urge Paper |
| `POST` | `/api/papers/{paper_id}/publish` | Publish Paper |
| `POST` | `/api/papers/{paper_id}/questions/remove` | Remove Questions |
| `POST` | `/api/papers/{paper_id}/reopen` | Reopen Paper |
| `GET` | `/api/papers/{paper_id}/statistics` | Get Statistics |

## questions

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/questions` | List Questions |
| `POST` | `/api/questions/batch-delete` | Batch Delete |
| `DELETE` | `/api/questions/{question_id}` | Delete Question |
| `PUT` | `/api/questions/{question_id}` | Update Question |

## spaces

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/spaces` | List Spaces |
| `POST` | `/api/spaces` | Create Space |
| `POST` | `/api/spaces/join` | Join Space |
| `DELETE` | `/api/spaces/{space_id}` | Dissolve Space |
| `GET` | `/api/spaces/{space_id}` | Get Space |
| `PUT` | `/api/spaces/{space_id}` | Update Space |
| `POST` | `/api/spaces/{space_id}/leave` | Leave Space |
| `GET` | `/api/spaces/{space_id}/members` | List Members |
| `DELETE` | `/api/spaces/{space_id}/members/{user_id}` | Remove Member |
| `GET` | `/api/spaces/{space_id}/papers` | List Space Papers |

## urges

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/urges` | My Urges |
| `POST` | `/api/urges/clear` | Clear Urges |
| `DELETE` | `/api/urges/{urge_id}` | Delete Urge |
| `POST` | `/api/urges/{urge_id}/read` | Read Urge |

## users

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `PUT` | `/api/users/me` | Update Profile |
| `POST` | `/api/users/me/avatar` | Upload Avatar |
| `DELETE` | `/api/users/me/email` | Unbind Email |
| `PUT` | `/api/users/me/email` | Commit Email Change |
| `PUT` | `/api/users/me/email-binding` | Bind Email |
| `POST` | `/api/users/me/email-change` | Start Email Change |
| `GET` | `/api/users/me/model-settings` | Read Model Settings |
| `PUT` | `/api/users/me/model-settings` | Save Model Settings |
| `POST` | `/api/users/me/model-settings/test-deepseek` | Test Deepseek |
| `POST` | `/api/users/me/model-settings/test-mineru` | 测试 MinerU 连接与鉴权（不验证文件解析） |
| `PUT` | `/api/users/me/user-no` | Change User No |

共 125 个 HTTP 操作。WebSocket 契约与启动配置见根目录 README。
