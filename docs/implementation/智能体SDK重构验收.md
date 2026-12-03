# 智能体 SDK 重构验收

在 `agent` 工作区按已确认规格对照 42 项功能基线。基线盘点提交为 `a805e46`，规格确认为 `2058d2a`。表中列出相应功能的实现、修复或验证提交。未落定的部分按源码与测试单独注明。[功能基线](../requirements/智能体重构功能基线.md) · [确认规格](../requirements/智能体SDK重构功能规格.md)

2026-12-03，补齐来源冲突追问后的后端全量回归通过 **2,058 例和 81 个子测试**，耗时 12 分 31 秒，退出码 0。本轮包含 `9c37c1ea` 的事务边界用例、`aadab88e` 的分组入库用例，以及普通与历史创新会话的两种取材冲突回归。前一轮在补充上述分组与冲突用例前通过 2,055 例和 81 个子测试。后端 Ruff 通过，Pyright 指定工作树的 `backend/.venv` 后为 0 错误、0 警告。运行时 OpenAPI 与根契约一致，共 101 个路径、125 个 HTTP 操作。

首轮以 54 个测试函数抽查基线，参数化后共 78 例，77 例首次通过。A09 的符号审核单跑两次通过，后续合跑见文末。每行的用例只说明该场景，多个功能可共用一例。隔离回归采用临时 SQLite、进程内 FakeRedis 和模型替身。

工作台浏览器回归 121 组通过。TypeScript 类型检查和生产构建通过，ESLint 留有 1 条既有 Fast Refresh 警告。Windows 构建将 `TEMP`、`TMP` 指向可写的仓库数据临时目录后，`npm run build` 成功。

`d26766f4` 的性能复测包括 20 次请求，每个入口各 5 次单题、5 次三题，合计交付全部 40 道。聊天单题平均 2.86 秒、批量每道 1.65 秒，参数 API 分别为 2.25 秒和 1.24 秒。`355ce67` 的重复题实验在两个入口分别申请 15 道、交付 5 道。真实模型下每道合格题平均 60 秒的目标待验。[出题耗时测量](出题耗时测量.md)

## A 组 · 智能体、出题与审批

| 编号与能力 | 产品或源码入口 | 隔离验证 | 已知提交 | 覆盖与待核实项 |
| --- | --- | --- | --- | --- |
| A01 · 会话列表、打开与续聊 | [路由](../../backend/app/api/chat.py) · [历史侧栏](../../frontend/src/components/layout/HistorySidebar.tsx) | 4 例通过<br>[test_create_and_delete_chat_session](../../backend/tests/test_chat.py)<br>[test_generation_alias_continues_saved_slots](../../backend/tests/test_chat_modes.py) | `b115bf7`、`b31a40a`、`77fc0d4` | 浏览器重开旧快速和创新会话使用统一图标，可继续原请求、附件切换与待确认预览。 |
| A02 · 闲聊、记忆与建议切换 | [意图](../../backend/app/services/rag/intent.py) · [短期记忆](../../backend/app/services/rag/memory.py) | 3 例通过<br>[test_conversation_uses_one_model_request_per_turn](../../backend/tests/test_chat_smalltalk.py)<br>[test_history_restores_and_clears_pending_text_mode_switch](../../backend/tests/test_chat_modes.py) | `5476011`、`b31a40a`、`1c84a04` | 闲聊轮次模型调用与重新打开待切换会话。另用隔离 HTTP 会话连续发送 6 条有序标记，第 6 次 SDK 输入含最近 4 轮及本轮消息；重开会话仍可读出全部 6 条用户消息。 |
| A03 · 按题型和难度补齐条件 | [SDK 工具](../../backend/app/services/rag/sdk_tools.py) · [条件归并](../../backend/app/services/rag/slots.py) · [对话流程](../../backend/app/services/rag/chat_flow.py) | 3 例通过<br>[test_generation_exposes_materials_and_preserves_partial_requirements](../../backend/tests/test_sdk_modes.py)<br>[test_chat_preserves_separate_quotas_for_the_same_question_type](../../backend/tests/test_chat_requirements.py) | `51be55d`、`f63bfee`、`116403b`、`c3e82e7`、`a773367`、`2b72873`、`04c6238` | 缺数量时继续收集并保留已填项，同一题型不同难度分别保留配额。 |
| A04 · 创新多题与图片要求 | [模式分派](../../backend/app/services/rag/skills.py) · [创新分支](../../backend/app/services/rag/chat_flow.py) | 首轮 3 例及分组入库用例通过<br>[test_one_chat_message_persists_each_creative_quota](../../backend/tests/test_chat_creative_persistence.py)<br>[test_creative_refill_retains_source_scope_image_directive_and_run](../../backend/tests/test_chat_merge_acid.py) | `b115bf7`、`116403b`、`c3e82e7`、`a773367`、`04c6238`、`9d55d7d`、`aadab88e` | 创新补题保留图片指令。一条聊天消息请求 2 道中等单选和 1 道高难计算，按返回的 `batch_id` 回读题库，三道题的题型、难度、创新分类及 ID 均与交付一致。 |
| A05 · 来源选择、母题与出处 | [输入契约](../../backend/app/schemas/api.py) · [来源选择](../../frontend/src/components/tabs/GenerateTab/ChatInput.tsx) · [原文取题](../../backend/app/services/rag/original_source.py) | 3 例通过<br>[test_new_task_passes_verifiable_parent](../../backend/tests/test_generate.py)<br>[test_missing_parent_requires_attachment_with_question_or_changed_scope](../../backend/tests/test_chat_requirements.py) | `8315ecd`、`b750ea0`、`b115bf7`、`c3e82e7`、`a773367`、`43fd64e` | 参数新题有可定位母题。缺母题时以用户补充的例题或调整后的范围恢复。浏览器覆盖仅有原文时通过同一聊天入口选择操作或输入文字。[来源冲突回归](../../backend/tests/test_sdk_modes.py)覆盖界面选择和文字相悖、同条文字要求互斥两种情况，普通与历史创新会话均可保留配额，直到用户明确来源。四种操作交付后的出处回显待逐项核实。 |
| A06 · 原题缺额二次选择 | [原题服务](../../backend/app/services/rag/original_source.py) · [缺额提示](../../frontend/src/components/ui/OriginalShortageNotice.tsx) | 1 例通过<br>[test_variant_refill_requires_explicit_confirmation_and_only_fills_deficit](../../backend/tests/test_original_generation.py) | `8315ecd`、`b750ea0`、`c3e82e7` | 显式确认才补变式，只补缺额。浏览器验证重解析时可选已发布原文、界面按服务端缺额提示操作。两条选择路径的最终题卡页码待逐项核实。 |
| A07 · 参数任务、取消和找回 | [生成接口](../../backend/app/api/generate.py) · [任务恢复](../../frontend/src/store/useGenerationTask.ts) | 2 例通过<br>[test_request_id_replay_finds_original_and_does_not_dispatch_twice](../../backend/tests/test_generation_cancellation.py)<br>[test_cancel_queued_is_idempotent_and_never_executes_models](../../backend/tests/test_generation_cancellation.py) | `f313a2f`、`1e4c098`、`0e4d7055`、`43fd64e` | 相同请求 ID 找回原任务，排队时取消可重放。离线单题与三题批次结果见耗时记录。真实 60 秒目标待验。 |
| A08 · 检索、考点规划与流式命题 | [检索](../../backend/app/services/rag/retrieval.py) · [命题](../../backend/app/services/rag/question_gen.py) | 2 例通过<br>[test_rolling_parser_emits_complete_questions_before_stream_ends](../../backend/tests/test_question_stream.py)<br>[test_hyde_cache_write_failure_preserves_generated_context](../../backend/tests/test_generation_recovery_regressions.py) | `f313a2f`、`f1c3d23`、`0e4d7055` | 已完成的题可从流中提前解析，HyDE 缓存写入失败时仍保留上下文。待核实真实模型、检索服务各自耗时。 |
| A09 · 独立求解与答案核查 | [符号求解](../../backend/app/services/question_symbolic.py) · [审核](../../backend/app/services/question_review.py) | 首轮合跑失败，后续符号与审核定向回归通过<br>[test_symbolic_review_bypasses_llm_solve_and_rejects_equivalent_single_options](../../backend/tests/test_question_review.py) | `0d8a2fa`、`b14d894`、`0e4d7055`、`c3e82e7`、`d26766f4` | 相同题目、待核答案和有序选项复用已经完成的符号验算，变更后重算。符号与审核定向合跑 55 例通过。真实模型回退耗时待测。 |
| A10 · 审核、查重、分组与补题 | [查重](../../backend/app/services/question_dedup.py) · [交付](../../backend/app/services/question_delivery.py) | 2 例通过<br>[test_arbitration_when_judges_disagree](../../backend/tests/test_question_review.py)<br>[test_three_refill_rounds_report_zero_delivery_and_all_candidate_rejections](../../backend/tests/test_question_delivery.py) | `2f720ef`、`b14d894`、`307ed63`、`0e4d7055`、`c3e82e7`、`a773367` | 双评争议触发仲裁，补三轮仍无合格题时保留拒绝与缺额。假模型两入口实测见文首，真实模型端到端耗时待验。 |
| A11 · 聊天请求恢复与清空预览 | [聊天接口](../../backend/app/api/chat.py) · [前端状态](../../frontend/src/store/AppContext.tsx) | 2 例通过<br>[test_published_batch_recovers_only_surviving_current_questions](../../backend/tests/test_chat_requests.py)<br>[test_committed_decision_survives_lost_response](../../backend/tests/test_approval_recovery.py) | `1e4c098`、`4f6ab3c`、`b115bf7`、`fee1b28`、`1c84a04`、`104227f`、`77fc0d4` | 恢复时只交付仍存在的题，确认响应丢失后可重取回执。浏览器验证运行中禁止清空、暂停时等待已提交批次、清空失败重试，以及请求恢复后仅保留当前会话状态。 |
| A12 · 多种附件与历史引用 | [文件服务](../../backend/app/services/chat_attachments.py) · [读取工具](../../backend/app/services/rag/chat_attachment_context.py) | 2 例通过<br>[test_mode_switch_reuses_original_attachments_after_reopening_history](../../backend/tests/test_chat_attachments_api.py) | `257e537`、`116403b`、`a773367` | 重开会话并切换模式可重用原附件。浏览器验证选择、拖放、粘贴混合文件及发送顺序。25 MiB 边界的界面提示与真实扫描件 OCR 待验。 |
| A13 · 教材和附件知识答疑 | [SDK 模式](../../backend/app/services/rag/sdk_runtime.py) · [答疑](../../backend/app/services/rag/qa.py) | 1 例通过<br>[test_qa_first_model_call_contains_both_sources_and_answers_directly](../../backend/tests/test_sdk_modes.py) | `257e537`、`116403b`、`e687dcf`、`77fc0d4` | 验证同轮模型输入和答复使用两份材料。已提交简化稿无匹配时回查原文。待核实真实模型回答的引用与越界拒答。 |
| A14 · 受限数据查询和写预览 | [SDK 查询及预览工具](../../backend/app/services/rag/sdk_data_tools.py) · [受限查询](../../backend/app/services/rag/data_agent.py) | 11 例通过<br>[test_data_tools_query_then_preview_without_mutating_paper](../../backend/tests/test_sdk_modes.py)<br>[test_count_uses_all_owned_rows_beyond_orm_caps](../../backend/tests/test_data_agent.py) | `5476011`、`0551621`、`116403b` | 执行具名查询工具，计数覆盖全部本人记录，改名预览后重读试卷仍为原名。 |
| A15 · SQL 审批、重放与旧确认 | [SQL 审批](../../backend/app/services/rag/data_approvals.py) · [预览与执行](../../backend/app/services/rag/data_agent.py) · [审批界面](../../frontend/src/components/tabs/GenerateTab/ChatInput.tsx) | 3 例通过<br>[test_committed_decision_survives_lost_response](../../backend/tests/test_approval_recovery.py)<br>[test_concurrent_opposite_decisions_have_one_receipt](../../backend/tests/test_approval_recovery.py)<br>[test_legacy_preview_survives_later_query_and_uses_remaining_ttl_and_permissions](../../backend/tests/test_approval_recovery.py) | `60580fe`、`4f6ab3c`、`fee1b28`、`104227f`、`045deca` | 对同一审批作相反决定只产生一个回执。旧确认继承剩余有效期并复查权限。失败注入后业务更新和回执一同回滚，可安全重试；首次决策提交后响应丢失可恢复。已有历史数据库迁移至审批表的隔离覆盖见 `test_agent_main_migration.py`。浏览器覆盖第二标签页按已提交决定刷新。 |
| A16 · 修题草稿与版本冲突 | [修订服务](../../backend/app/services/chat_question_revision.py) · [修订面板](../../frontend/src/components/tabs/GenerateTab/QuestionRevisionPanel.tsx) | 1 例通过<br>[test_manual_question_edit_conflicts_with_draft_save](../../backend/tests/test_chat_question_revision.py) | `43ea506`、`e2f938d`、`8b9f88e` | 原题在另一入口编辑后，旧草稿保存时触发冲突。待核实工作台预览和收藏两个入口的丢弃、保存回显。 |

## B 组 · 账号、题库与检索

| 编号与能力 | 产品或源码入口 | 隔离验证 | 已知提交 | 覆盖与待核实项 |
| --- | --- | --- | --- | --- |
| B01 · 开户、账号密码和邮箱登录 | [登录页](../../frontend/src/components/auth/LoginPage.tsx) · [认证路由](../../backend/app/api/auth.py) | 3 例通过<br>[test_two_login_methods_infer_role_and_reject_role_input](../../backend/tests/test_auth.py) | `937b83d`、`bd6fd5c` | 两种登录均由后端推断角色，拒绝客户端指定角色。部署启用的人机验证及邮件投递待核实。 |
| B02 · 刷新轮换与退出 | [前端会话](../../frontend/src/store/AuthContext.tsx) | 1 例通过<br>[test_refresh_rotation_replay_and_csrf](../../backend/tests/test_auth.py) | `bd6fd5c`、`ab7d2b7` | 验证刷新轮换、旧凭证重放及 CSRF。浏览器多标签恢复与退出待核实。 |
| B03 · 个人资料与邮箱安全 | [个人中心](../../frontend/src/components/tabs/ProfileTab/index.tsx) · [个人接口](../../backend/app/api/users.py) | 2 例通过<br>[test_verified_email_cannot_bypass_double_email_change](../../backend/tests/test_email_binding.py) | `1533832`、`babcfed` | 已验证邮箱仍须满足换绑校验。头像、学工号和找回流程在浏览器的回显待核实。 |
| B04 · 个人模型设置与试填 | [设置弹窗](../../frontend/src/components/tabs/ProfileTab/ApiConfigModal.tsx) · [解析服务](../../backend/app/services/model_settings.py) | 1 例通过<br>[test_test_deepseek_prefers_provided_key](../../backend/tests/test_model_settings.py) | `47bb04e`、`3a696f9` | 试填 DeepSeek 配置优先于已存配置。浏览器覆盖试填、保存、遮罩回读和清除配置。真实提供商连通性待核实。 |
| B05 · 管理员开户与账号管理 | [管理页](../../frontend/src/components/admin/AdminPanel.tsx) · [账号和概览](../../backend/app/api/admin.py) | 1 例通过<br>[test_admin_can_create_and_filter_accounts](../../backend/tests/test_admin.py) | `a875d55`、`937b83d` | 管理员开通并筛选账号。后台改名、恢复、重置和统计摘要的浏览器联动待核实。 |
| B06 · 平台模型密钥及解析 | [平台配置](../../backend/app/api/admin_llm.py) | 1 例通过<br>[test_platform_key_roundtrip_keep_and_clear](../../backend/tests/test_platform_llm_settings.py) | `da88aa5`、`d0bc941` | 管理员保存、保留和清除平台密钥。部署默认模型切换后的真实请求待核实。 |
| B07 · 检索服务配置与重建 | [检索后台](../../frontend/src/components/admin/RagSettingsPanel.tsx) · [设置服务](../../backend/app/services/rag_settings.py) | 2 例通过<br>[test_embedding_changes_are_pending_while_rerank_changes_apply_immediately](../../backend/tests/test_admin_rag_settings.py) | `47bb04e`、`d9a574e` | 更换嵌入进入待重建状态，重排变更立即生效。真实索引重建与切换待核实。 |
| B08 · 题库与成员权限 | [题库页](../../frontend/src/components/tabs/BankTab/index.tsx) · [题库接口](../../backend/app/api/banks.py) · [归属校验](../../backend/app/deps.py) | 1 例通过<br>[test_three_member_roles_have_expected_capabilities](../../backend/tests/test_banks.py) | `acee5d7`、`937b83d` | 区分创建者、编辑、只读权限。退库和转让沿用 API，待核实旧按码入库拒绝路径。 |
| B09 · 文档上传、轮询和下载 | [文档界面](../../frontend/src/components/tabs/BankTab/BankViewModal.tsx) · [上传](../../frontend/src/components/tabs/BankTab/useDocUpload.ts) · [文档接口](../../backend/app/api/documents.py) | 1 例通过<br>[test_download_document_permissions](../../backend/tests/test_documents.py) | `acee5d7`、`c9ce7da` | 下载按成员授权。浏览器覆盖多文件队列重试、同名文档的选择、TXT 和 Markdown 预览、PDF 查看及 Office 文档下载提示。 |
| B10 · 解析、OCR 与双来源发布 | [解析器](../../backend/app/services/parsing/) · [资料服务](../../backend/app/services/documents.py) | 2 例通过<br>[test_ocr_failure_updates_both_statuses_and_can_recover](../../backend/tests/test_document_failure_recovery.py) | `d2d6b7d`、`8315ecd`、`b750ea0` | OCR 失败同步状态并可恢复。真实扫描教材的原文段落和简化稿质量待核实。 |
| B11 · 库内检索与重排 | [检索接口](../../backend/app/api/documents.py) | 1 例通过<br>[test_search_hybrid_rerank](../../backend/tests/test_documents.py) | `f313a2f`、`47bb04e` | 在隔离索引上从检索 API 运行混合召回与重排。真实检索模型的排序质量待核实。 |

## C 组 · 题目、试卷与学习空间

| 编号与能力 | 产品或源码入口 | 隔离验证 | 已知提交 | 覆盖与待核实项 |
| --- | --- | --- | --- | --- |
| C01 · 预览、筛选与编辑本人题 | [预览](../../frontend/src/components/tabs/PreviewTab/index.tsx) · [题卡](../../frontend/src/components/tabs/PreviewTab/QuestionCard.tsx) · [题目 API](../../backend/app/api/questions.py) | 1 例通过<br>[test_question_update_and_delete](../../backend/tests/test_generate.py) | `f313a2f`、`0e434fc`、`8b9f88e` | 经题目 API 修改和删除。待核实工作台筛选、公式渲染与批量选择。 |
| C02 · 收藏、分组与移动 | [收藏页](../../frontend/src/components/tabs/FavoritesTab/index.tsx) · [收藏 API](../../backend/app/api/favorites.py) | 1 例通过<br>[test_rename_and_delete_group_moves_to_default](../../backend/tests/test_favorites.py) | `5ef435a` | 改名后删除自建组，收藏移回默认组。浏览器取消星标与删除原题的两种操作待核实。 |
| C03 · Word 导出 | [导出设置](../../frontend/src/components/tabs/PreviewTab/ExportModal.tsx) · [文档生成](../../backend/app/services/export_docx.py) | 1 例通过<br>[test_docx_download_preserves_chinese_and_editable_math](../../backend/tests/test_export_docx.py) | `1c430da`、`bb0a4c6` | 从下载的 DOCX 检查中文和可编辑公式。工作台设置题型顺序、答案位置后的成品待核实。 |
| C04 · 组卷发布与试题快照 | [组卷配置](../../frontend/src/components/tabs/PreviewTab/AssembleModal.tsx) · [试卷服务](../../backend/app/services/papers.py) | 1 例通过<br>[test_create_published_paper_snapshot](../../backend/tests/test_papers.py) | `494d78c` | 教师发布时保留题目快照。浏览器勾选、未勾选以及学生个人练习入口待核实。 |
| C05 · 组卷记录与整卷操作 | [组卷记录](../../frontend/src/components/tabs/RecordsTab/index.tsx) · [试卷 API](../../backend/app/api/papers.py) | 1 例通过<br>[test_delete_record_keeps_published_paper](../../backend/tests/test_papers.py) | `494d78c`、`4f6ab3c` | 从记录移出后已发布卷仍保留。浏览器确认删除或改名后同步记录和已打开试卷，删除会清除待打开的目标。停发和恢复的浏览器联动待验。 |
| C06 · 空间成员和加入码 | [空间页](../../frontend/src/components/tabs/SpaceTab/index.tsx) · [空间接口](../../backend/app/api/spaces.py) | 1 例通过<br>[test_student_join_and_duplicate](../../backend/tests/test_spaces.py) | `494d78c` | 学生凭空间码加入及重复加入处理。待核实教师解散、学生退出后的工作台状态。 |
| C07 · 按空间发布、停发及撤下 | [发布逻辑](../../backend/app/services/papers.py) | 1 例通过<br>[test_stop_resume_and_delete_publication](../../backend/tests/test_papers.py) | `494d78c`、`4f6ab3c` | 停发、恢复及删除发布。待核实多空间对同卷的发布范围、起止时间和复盘设置。 |
| C08 · 开始作答、复盘与重做 | [作答页](../../frontend/src/components/tabs/RecordsTab/AnswerView.tsx) · [作答接口](../../backend/app/api/attempts.py) | 2 例通过<br>[test_review_gated_by_allow_review](../../backend/tests/test_attempts.py)<br>[test_attempt_lifecycle_objective_and_subjective](../../backend/tests/test_attempts.py) | `494d78c`、`4f6ab3c` | 从学生作答到交卷、按许可读取复盘。浏览器断开后返回原作答与允许重做待核实。 |
| C09 · 客观与主观题批阅 | [判分](../../backend/app/services/grading.py) · [交卷事务](../../backend/app/services/attempts.py) | 1 例通过<br>[test_attempt_lifecycle_objective_and_subjective](../../backend/tests/test_attempts.py) | `494d78c` | 混合题型计分，未配置模型时拒绝含非空主观作答的交卷。真实裁分质量与模型故障降级待核实。 |
| C10 · 教师讲解与统计 | [讲解页](../../frontend/src/components/tabs/SpaceTab/ExplainView.tsx) · [统计接口](../../backend/app/api/papers.py) | 2 例通过<br>[test_attempt_lifecycle_objective_and_subjective](../../backend/tests/test_attempts.py)<br>[test_statistics_permissions](../../backend/tests/test_attempts.py) | `494d78c` | 核对提交后统计以及学生和非目标空间的访问边界。工作台逐题导航、选项分布回显待核实。 |
| C11 · 站内通知与催交 | [顶栏](../../frontend/src/components/layout/TopBar.tsx) · [通知](../../backend/app/api/notifications.py) · [催交](../../backend/app/api/urges.py) | 2 例通过<br>[test_urge_paper_flow](../../backend/tests/test_papers.py)<br>[test_urge_single_read_and_delete](../../backend/tests/test_papers.py) | `5ef435a`、`4f6ab3c` | 验证催交、冷却、单人已读与删除共享记录。待核实顶栏最近 50 条与未读数联动。 |

## D 组 · 运维、评估与部署

| 编号与能力 | 产品或源码入口 | 隔离验证 | 已知提交 | 覆盖与待核实项 |
| --- | --- | --- | --- | --- |
| D01 · 健康检查、台账与运维查询 | [运维页](../../frontend/src/components/admin/ops/OpsPages.tsx) · [运维接口](../../backend/app/api/admin_ops.py) · [健康检查](../../backend/app/api/health.py) | 3 例通过<br>[test_actual_paths_publish_completed_runs_to_admin_queries](../../backend/tests/test_ops_entry_query_integration.py) | `35faf02`、`2378912`、`0e4d7055`、`1c84a04` | 从真实应用入口产生参数和聊天运行，管理员随后查询。部署健康各分项与客户端时间待核实。 |
| D02 · 结构化事件与可选离线评估 | [运行事件](../../backend/app/services/run_events.py) · [评估入口](../../backend/app/evaluation/__main__.py) · [运维手册](../../docs/operations/运维后台运行手册.md) | 4 例通过<br>[test_model_stream_records_one_sanitized_outcome](../../backend/tests/test_run_events.py)<br>[test_cli_rejects_unapproved_data_before_constructing_judge](../../backend/tests/test_deepeval_offline.py) | `5fbb03e`、`116403b`、`0e4d7055`、`6bd4b6d` | 模型流只产生一次脱敏终态，评估 CLI 拒绝未获准的数据。基于获许可语料的真实裁判评估待核实。 |
| D03 · 单 worker 故障恢复 | [服务生命周期](../../backend/app/main.py) | 1 例通过<br>[test_restart_recovers_published_document_for_generation](../../backend/tests/test_document_failure_recovery.py) | `4f6ab3c`、`8315ecd`、`257e537` | 验证重启恢复的已发布文档可再出题。待核实同时有批卷、删除、附件等任务时的完整单进程重启。 |
| D04 · 账号初始化、迁移与发布 | [管理脚本](../../backend/scripts/) · [迁移](../../backend/alembic/) · [持续集成](../测试与持续集成.md) | 1 例通过<br>[test_bootstrap_creates_no_email_admin_once](../../backend/tests/test_admin_bootstrap.py) | `ffaa3c7`、`937b83d`、`0c23e66` | 首位管理员只初始化一次。部署工作流及升级旧数据后的登录、题目和会话恢复待核实。 |

## 重跑与证据边界

每行的测试链接指向用例所在文件，链接文字为完整函数名。从仓库根目录可用以下命令复核 A09，其他行只需替换测试路径和函数名。使用后端环境与隔离夹具。

```powershell
& 'backend/.venv/Scripts/python.exe' -m pytest -q 'backend/tests/test_question_review.py::test_symbolic_review_bypasses_llm_solve_and_rejects_equivalent_single_options'
```

上一轮全量失败的 22 个节点均在上述后端全量回归中通过。涉及 12 个变式独立求解（`d852e0c2`）、2 个符号验算（`d26766f4`）、3 个聊天场景及 1 个历史创新补题（`6631371c`）、1 个师生全流程（`ddfac51f`）、3 个事务入口（`9c37c1ea`）。[事务入口回归](../../backend/tests/test_generation_review_transactions.py)覆盖同步参数出题、异步任务和聊天，逐个观察模型调用时业务事务已释放。共享审核若遇到调用方仍有活动事务，会在调用模型前返回错误，由调用方决定提交或回滚。

复核上述全量结果的命令如下。

```powershell
& 'backend/.venv/Scripts/python.exe' -m pytest -q -n 4 --dist loadfile --show-capture=no --tb=short -p no:cacheprovider
```

性能口径回归共 10 项，覆盖实交题数、缺额、失败和客户端可见时间。

## 独立审查修复复验

2026 年 12 月 3 日，以 `1c21141c` 为审查基线。H1–H5 和 M1–M15 的修复已落在 `agent`，本轮应用复测固定在 `224ecd27`。

| 审查项 | 复验结果 | 修复提交 |
| --- | --- | --- |
| H1、M3、M4 | 目录和学习目标不能充当母题。连续 Word 选择题逐题组合，带「下列」的完整判断题仍可识别。 | `4320cf9b`、`224ecd27` |
| H2、H3、H4、M5 | 纯知识点路线不带题面参考，教材缺额只能由有教材出处的题目补充。生成和修补后均拒绝复用母题题干。旧任务的隐式取材策略得以保留。 | `4320cf9b`、`224ecd27` |
| H5、M15 | 离线 HTTP 捕获验证官方地址 `store=false`、闲聊 600 token、答疑 2400 token 及兼容地址关闭思考的探测。 | `6bbad3c0` |
| M1、M2、M6、M7、M8、M14 | 补条件时延续有效截图，明确排除时移除截图及其范围。取材冲突保留配额和附件，下拉可空正文确认。参数任务恢复保留知识点授权，明确同意可直接生成。 | `ac0a92c8` |
| M13 | 接续模式建议保留原消息。旧纯文本状态可恢复。暂停后允许重试，接续成功时关闭旧尝试。断线与手动查询均用当前会话详情恢复审批和最新题目批次。 | `ac0a92c8`、`21a4baff` |
| M9、M10、M11 | 参数终态以 120 秒为观察边界，浏览器保留已知 HTTP 失败。单个转发卡住时保留已观察的样本事实，只回收对应进程树，继续后续样本。 | `11a227cd` |
| M12 | 作答明细和统计均可按 `80` 与 `80.0` 匹配，仍按空间归属过滤。 | `9fa31441` |

- 后端全量初跑 2089 项通过，另有 81 个子用例通过。一项失败暴露没有轮次回执的旧 SQL 待续记录兼容问题，修复见 `21a4baff`。修复后，包含该用例的会话与事务回归 58 项通过。母题与出题链路的定向回归 207 项通过，计时回归 21 项通过。
- 前端主线 124 组通过，鉴权浏览器回归完成，运维浏览器 14 组通过。TypeScript 与 ESLint 检查通过，ESLint 保留一条既有 Fast Refresh 警告。标准 Windows Vite 构建受 esbuild 临时文件访问拒绝阻塞，浏览器产物检查使用 `--target esnext --minify false` 构建。
- [接口文档](../api.md) 和 OpenAPI 已与应用重新生成的契约比对。原始审查编号所对应的功能规格见[智能体 SDK 重构功能规格](../requirements/智能体SDK重构功能规格.md)。[出题耗时测量](出题耗时测量.md)保留离线测量和真实模型验收的取样口径。
