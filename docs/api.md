# MathCraft API

本文件由根目录 `openapi.json` 自动生成；运行时契约以 `/openapi.json` 和 `/docs` 为准。

后端入口为 `app.main:app`，示例地址 `http://127.0.0.1:8000`。除健康检查及公开认证流程外，受保护 HTTP 接口使用 `Authorization: Bearer <access_token>`；刷新要求 HttpOnly Cookie、可信 Origin 和 `X-CSRF-Token`；退出另外要求本标签的 `Authorization`，仅撤销该访问令牌绑定的会话，不清除其他会话的共享 Cookie。

认证、资料字段、错误响应以 OpenAPI schema 为准，不再使用历史单用户设置接口。完整认证与迁移约定见 [用户系统实施规格](implementation/用户系统实施规格.md) 和[认证设计](requirements/用户系统功能规格.md)。

模型凭据使用 `/api/users/me/model-settings`，知识库资料使用 `/api/banks`；旧 `/api/settings` 与 `/api/knowledge-bases` 不属于当前后端契约。批量开户、平台模型测试和用量统计见[管理后台设计](design/管理后台账号与模型用量设计.md)。嵌入与重排通过管理员专用 `/api/admin/rag-settings` 维护；嵌入模型或地址变更先保存待应用值，另行提交重建后才切换，使用方法见 [设置拆分与保存反馈设计](design/设置拆分与保存反馈设计.md)。配置优先级、保存与测试规则见 [模型配置与入库流程](design/模型配置来源与普通知识库流程.md)，权限、完成情况及验收边界见 [知识库模块说明](design/知识库模块说明.md) 和[扫描 PDF 策略](design/扫描PDF云端OCR策略.md)。

`PUT /api/users/me/model-settings` 和 `POST /api/users/me/model-settings/test-deepseek` 省略 `deepseek_base_url` 或传入 `null` 时沿用已保存的个人地址。空字符串或全空白表示使用平台默认地址。测试仅对本次请求生效，保存时才清除个人地址。

`GET /api/health/live` 返回进程存活状态。`GET /api/health/ready` 检查数据库、Redis 和 Chroma，任一失败返回 `503`。`GET /api/health` 保留诊断响应，依赖故障使用固定状态。

个人 DeepSeek 连接测试与出题任务进度仅返回固定脱敏错误提示。个人模型设置的 `mineru_using_default` 仅在未配置个人 Token 且服务端默认 Token 存在时为真，不代表凭据已通过鉴权；两者均缺失时连接测试返回 `400 MINERU_TOKEN_MISSING`，不发起外部请求。检索使用文档已发布的内容来源，`hybrid` 只融合向量与稀疏结果，`hybrid_rerank` 另行调用重排。修复与验收记录见[设置设计](design/设置拆分与保存反馈设计.md#模型配置与检索审查修复2026-11-14)。

删除资料或题库时，SQLite 写锁有限重试耗尽返回 `503 DATABASE_BUSY`；向量存储故障返回 `503 VECTOR_STORE_UNAVAILABLE`。登记持久删除意图后资源进入 `deleting`，登记意图后的向量故障仍可能返回 `503 VECTOR_STORE_UNAVAILABLE`；文件等后续清理未完成返回 `503 DELETION_PENDING`。两者均保留恢复记录，可重试并在启动时恢复；完整清理才返回 204。失败状态或零切片计数不能作为跳过向量清理的依据。试卷关闭、历史作答保留、任务持久化与删除边界见[数据一致性与故障恢复设计](design/数据一致性与故障恢复设计.md)。

单 worker 启动恢复将运行中的会话标为 `interrupted`，同一事务将对应仍为 `accepted`/`running` 的台账标为 `unknown`，错误码为 `EXECUTION_INTERRUPTED`；无持久任务或会话关联的历史台账不被扫描。

聊天工作台提供出题、知识答疑和数据管理三个入口。新出题会话使用 `generate`，历史 `creative` 会话可在同一出题模式续聊。消息响应、请求状态的 `result` 和会话详情可返回只读 `question_plan`，包含 `total_count`、`reason` 和 `allocations`；分组含 `target_chapter`、`type`、`difficulty`、`count`。内部要求、候选母题和审核进度不通过 `slot_state` 暴露。相同请求 ID 重放已保存的原轮次摘要，规划规则见[出题需求规划与配额设计](design/出题需求规划与配额设计.md)。确认原题缺额时提交 `original_shortage_confirmation`，包含当前卡片的 `message_id` 和 `choice`。旧页面仅发送确认文字时返回 `409 CHAT_ORIGINAL_SHORTAGE_REQUIRED`，提示刷新后重新确认。过期卡片返回 `409 CHAT_ORIGINAL_SHORTAGE_STALE`，相同 `request_id` 重放返回已接受的回执。本轮文字中的取材要求互相冲突时返回 `done=false` 和空题目列表，保留题型、数量和难度。当前工作台用文字回复；旧客户端兼容仅发送包含新 `request_id`、`source_clarification_id` 和 `source_mode` 的 JSON。`pending_source_clarification` 提供追问 `id` 和可选来源 `choices`，会话详情提供当前追问，消息响应和请求状态的 `result` 提供该轮回复。已处理或替换的追问返回 `409 CHAT_SOURCE_CLARIFICATION_STALE`。新建无教材会话时，向 `POST /api/chat/sessions` 发送 `{"mode":"generate","source":"attachment"}` 或 `{"mode":"qa","source":"attachment"}`。兼容模式 `creative` 也可使用该入口。数据管理单独发送 `{"mode":"data"}`。教材会话成对提交 `bank_id` 和 `document_id`，省略 `source`。只传一个 ID、将 `source=attachment` 与教材或数据模式并用均返回 422。出题和答疑按轮选材。本轮上传默认优先用附件，可明确要求“只用教材”或“结合教材和附件”。同一会话可用 JSON 点名历史文件或沿用附件追问。无教材且无附件时发送普通出题或答疑请求返回 `422 DOCUMENT_REQUIRED`。仅用附件生成的个人题目及批次归创建者，题目和单题修订会话的 `bank_id`、`document_id` 均为 `null`。混合取材保留教材绑定。教材撤权后，受限会话详情仅展示数据管理及独立附件消息，教材和混合轮次的结果仍需题库权限。升级至 `usage20261217` 的步骤见[后端迁移说明](../backend/README.md#迁移与验证)。`GET /api/chat/sessions` 的 `items[].mode` 返回最近保存的会话模式，取值与会话详情一致。`POST /api/chat/sessions/{session_id}/messages` 接受 JSON 和 `multipart/form-data`。上传附件时，`payload` 是包含 `request_id` 的 JSON 字符串，按发送顺序重复 `files` 字段。支持 PDF、DOCX、Markdown、PNG、JPEG 和 WebP。每条消息最多 4 个附件，单张图片最多 5 MiB，单个文档最多 20 MiB，合计最多 25 MiB。旧版 JSON 图片按 Base64 解码后的字节计量。发送响应和请求状态中的 `user_message` 表示消息已收录。收录后执行失败或中断时，可用新 `request_id` 与原请求 ID `retry_of` 提交 JSON 重试。会话详情的 `retryable_requests` 可恢复重试入口。会话详情的 `pending_confirmation` 返回当前会话仍有效的待确认操作。改名预览的 `new_name` 取自冻结快照。确认接口返回 `reply`、`done` 和实际提交的 `accepted`，重放返回已提交的首次决定回执。会话详情的 `pending_mode_switch` 和 `mode_suggestion_id` 提供当前建议的模式和标识。消息响应和请求状态的 `result` 通过 `suggested_template` 和 `mode_suggestion_id` 返回该轮建议。接受建议时提交新 `request_id`、`switch_only=true`、建议标识 `mode_suggestion_id` 和目标 `mode`，服务端按原消息正文和附件继续处理。已处理、已替换或目标模式不符时返回 `409 CHAT_MODE_SUGGESTION_STALE`。收到以上 409 后可重新读取会话详情获取当前状态。会话详情的 `messages[].attachments` 记录文件名、媒体类型、字节数、提取截断状态和认证下载路径。旧消息返回空数组。历史会话未保存模式时返回 `generate`。对话消息携带 request_id 时可按轮次暂停与查询结果；对话出题使用 request_id 幂等受理并支持取消；取消中仍占用生成门禁，一键清空的完整语义见[快速出题取消与清空](implementation/快速出题取消与清空.md)。单题修订会话使用题目 ID 建立绑定，消息需携带 request_id 和 revision_version。文档附件通过普通对话上传。单题修订保留现有 JSON 图片接口。会话详情返回当前 revision，各轮结果保留当时的预览。保存原题与放弃草稿需提交当前 version，版本或原题冲突返回 409。已保存的题目返回 `updated_at`。手动编辑提交完整题卡时要求读取时的 `expected_updated_at`，缺少该值返回 `428 QUESTION_UPDATE_VERSION_REQUIRED`。题目已更新时返回 `409 QUESTION_UPDATE_CONFLICT`，局部更新可单独提交要修改的字段。`PUT /api/questions/{question_id}` 的 `options` 每项须含字符串 `label` 和 `text`，格式错误返回 422，传空数组清空选项。参见[单题对话修订设计](design/单题对话修订设计.md)。数据查询结果保留稳定序号和原任务 ID，可在有效期内续读。写预览包含逐项目标、预期值和版本；确认后可重读原任务回执。参见[通用 Agent 工作流设计](design/通用Agent工作流设计.md)。

扫描件的简化稿和原文段落分别发布。文档接口返回 `simplified_status` 和 `original_status`，文档重新处理请求可提交 `source`，`original` 重解析原文，`simplified` 仅用已发布的扫描件原文生成简化稿。省略请求体沿用完整入库。接口返回 `202` 后可轮询文档详情。检索请求通过 `source` 选择来源，下载可通过同名参数选择文件。聊天出题支持 `original`、`variant_data`、`variant_context`、`new`，在聊天正文里表达取材要求。结果提供 `classification` 和 `provenance`。原题和变式需有完整的教材或附件母题。全新命题优先参考母题，用户明确允许时可按材料中的知识点创新。缺母题时，用户可以调整范围或在聊天中确认仅按知识点创新。原题不足时，消息回执返回 `original_shortage`，会话详情通过消息 ID 恢复确认卡。出题回执返回已持久化的题目 ID。`GET /api/generate/batches/latest` 按当前资源权限恢复最近已提交批次，返回 `batch_id` 和 `questions`。无可恢复批次时分别返回 `null` 和空数组。

章名与章号是普通出题范围。旧批次若已有 chapter_delivery，历史助手消息、请求状态与最近批次仍可读回。历史题目保留 target_chapter、实际 source_mode 和 provenance.section。proof 为独立证明题类型。证明题评分服务不可用时返回 503 PROOF_GRADING_UNAVAILABLE，可重新提交。参见[通用 Agent 工作流设计](design/通用Agent工作流设计.md)。

出题难度统一为低、中、高。旧值「地狱」按高档兼容，题目和收藏的高档筛选也包含历史地狱档题目。候选题拦截按题计数，候选产出不足或来源及调用失败按生成事件计数。对话消息可通过 `existing_questions` 提交最多 200 道已展示题目，每项含 `type`、`stem` 和可选的有序 `options`。旧字段 `existing_stems` 继续接受明确排除的题干。已交付题目的 `difficultyReview` 或 `difficulty_review` 可包含 `judgeTotals` 和试行盲评 `shadow`。难度缺额区分偏低、偏高与待复核。参见[出题审核设计](design/出题审核中间件设计.md)。

运维 V2 提供管理员只读概览、运行列表及基本详情，响应 `schema_version` 为 `v2`。查询仅投影正式 SQL 台账，支持受理时间、账号、入口、状态及会话／任务／批次筛选，列表使用 `limit`/`offset`；未知与空值保留，不返回正文或质量结论。`from`/`to` 只接受带时区的 ISO 8601 字符串；数字时间戳、无效日期及 UTC 范围溢出返回 `422 VALIDATION_ERROR`。SQLAlchemy Enum 结果解码失败返回 `503 OPS_DATA_UNAVAILABLE`，不回显内部值或 SQL。`error_code` 仅展示已确认的 RunErrorCode 安全分类；未知值显示 `UNKNOWN`，无错误保留 `null`，旧分类和自由文本不直接透传。对话出题写入正式台账，历史参数化运行仍可查询。部署须先升级迁移。表缺失、契约不兼容或读取失败返回 `503 OPS_DATA_UNAVAILABLE`，不回退合成数据。前端 V2 适配及隔离页面联调已完成，合并后及部署仍需验收。完整字段、错误和交接边界见[运维查询 V2 接口与查询设计](design/运维查询V2接口与查询设计.md)，职责见[三人分工](implementation/运维后台三人实施分工方案.md)。依赖监测、告警、质量统计、复杂清理、自监控和正文审计不属于当前接口范围。

出题轨迹预约与读取接口按 `question-traces` 分组，需登录并校验归属。出题执行的阶段元数据由 `app.services.run_events` 写入标准错误流。离线评估使用独立数据集及 `eval` extra。运维查询仍读取 SQL 台账。参见[运行事件与离线评估设计](design/运行事件与离线评估设计.md)。

## admin

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/admin/accounts` | List Accounts |
| `POST` | `/api/admin/accounts` | Create Account |
| `POST` | `/api/admin/accounts/batch-create` | Batch Create |
| `POST` | `/api/admin/accounts/batch-status` | Batch Status |
| `POST` | `/api/admin/accounts/import/preview` | Preview Accounts |
| `GET` | `/api/admin/accounts/page` | Page Accounts |
| `GET` | `/api/admin/accounts/template` | Account Template |
| `PATCH` | `/api/admin/accounts/{user_id}` | Update Account |
| `POST` | `/api/admin/accounts/{user_id}/disable` | Disable Account |
| `POST` | `/api/admin/accounts/{user_id}/reset-password` | Reset Password |
| `POST` | `/api/admin/accounts/{user_id}/restore` | Restore Account |
| `GET` | `/api/admin/llm-settings` | Read Llm Settings |
| `PUT` | `/api/admin/llm-settings` | Save Llm Settings |
| `POST` | `/api/admin/llm-settings/test` | Test Llm Settings |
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
| `GET` | `/api/admin/ops/runs/{run_id}` | 查询运行详情与模型诊断 |

## admin-usage

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/admin/usage/models` | Models |
| `GET` | `/api/admin/usage/overview` | Overview |
| `GET` | `/api/admin/usage/prices` | Prices |
| `PUT` | `/api/admin/usage/prices` | Save Price |
| `GET` | `/api/admin/usage/records` | Records |
| `GET` | `/api/admin/usage/trends` | Trends |
| `GET` | `/api/admin/usage/users` | Users |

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
| `GET` | `/api/chat/sessions/{session_id}/confirm/{confirm_id}` | Read Operation Receipt |
| `POST` | `/api/chat/sessions/{session_id}/messages` | 发送对话消息、确认取材或缺额、接受模式建议 |
| `GET` | `/api/chat/sessions/{session_id}/progress` | Read Generation Progress |
| `POST` | `/api/chat/sessions/{session_id}/question-revision/discard` | Discard Question Revision |
| `POST` | `/api/chat/sessions/{session_id}/question-revision/save` | Save Question Revision |
| `GET` | `/api/chat/sessions/{session_id}/requests/{request_id}` | Read Chat Request |

## question-traces

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/chat/sessions/{session_id}/question-traces` | 预约采集下一次出题轨迹 |
| `GET` | `/api/question-traces/{trace_id}` | 读取本人出题轨迹 |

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
| `GET` | `/api/generate/batches/latest` | Latest Batch |
| `GET` | `/api/generate/batches/{batch_id}` | Saved Batch |

## health

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/health` | Health |
| `GET` | `/api/health/live` | Liveness |
| `GET` | `/api/health/ready` | Readiness |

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

共 139 个 HTTP 操作。WebSocket 契约与启动配置见根目录 README。
