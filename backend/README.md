# MathCraft 后端

基于 FastAPI、SQLAlchemy、Alembic、SQLite、Redis 和 Chroma，提供账号与权限、题库文档、混合检索、出题、组卷、作答及批卷接口。ASGI 入口为 `app.main:app`。

教材 PDF 入库保留来源页范围与版本身份。内部 Agent 工具可按已读引用渲染原页，用于核对 OCR 公式；命题、审核和重试共用本轮依据。工具需要对话模型支持图像，不新增用户原页预览接口，详见[扫描 PDF 策略](../docs/design/扫描PDF云端OCR策略.md)。

新出题采用 AI 审题、独立求解与工具验证、按错误依据修复，再由一轮终稿检查修复核对成品并执行本地校验，最多并行处理三道候选。验证范围与异常边界见[出题审核设计](../docs/design/出题审核中间件设计.md)。

出题和答疑共用教材、会话附件和混合取材。仅用附件时无需题库，生成的个人题目由创建者管理。已有部署启动前请按[迁移与验证](#迁移与验证)升级数据库。

## 目录结构

```text
backend/
├── app/
│   ├── main.py          # 应用入口
│   ├── config.py        # 配置定义与 backend/.env 加载
│   ├── api/             # HTTP 与 WebSocket 路由
│   │   ├── admin_usage.py # 模型用量和单价管理
│   │   ├── admin_ops.py # V2 管理员只读运行查询
│   │   └── export.py    # POST /api/export/docx 与导出请求契约
│   ├── evaluation/      # 答疑、出题、Agent 轨迹与多轮对话的独立采集和评分
│   ├── models/          # 数据库模型
│   │   └── ops_run.py   # 最小运行摘要、UTC 时间和状态分类
│   ├── schemas/         # 请求与响应契约
│   │   ├── question.py   # 用户要求、出题方案与题目契约
│   │   └── ops.py      # V2 查询参数与响应模型
│   └── services/        # 认证、文档、RAG 与教学业务
│       ├── question_planning.py # 用户硬约束、有限方案与配额校验
│       ├── question_delivery.py # 统一策略、逐章缺额与来源验收
│       ├── question_turn.py # 候选审核、检查点与续接
│       ├── ops_queries.py # 复用正式 ops_runs 映射，缺少模型时报告不可用
│       ├── export_docx.py # Word 排版及数学公式转换
│       ├── run_events.py # 出题阶段事件与线程上下文传递
│       ├── ops_runs.py  # 台账受理、观察与批次同事务完成写入
│       ├── generation_lifecycle.py # 出题受理、异常收尾及在途运行封口
│       ├── generation_cancellation.py # 生成与审核的协作取消边界
│       └── rag/         # 教材检索与对话
│           ├── skills.py # 模式分发与领域执行上下文
│           ├── sdk_runtime.py # Agents SDK 运行器和模型快照
│           ├── chat_attachment_context.py # 会话附件选取、检索与精读
│           ├── attachment_generation.py # 附件取材与母题证据
│           ├── sdk_tools.py   # 教材、附件、出题条件工具
│           ├── data_workflow.py  # 数据管理：多轮查询、附件、写预览与回执
│           ├── data_results.py   # 限时查询快照与稳定序号
│           ├── sdk_data_tools.py # 数据筛选和结果目标契约
│           ├── sdk_validation_tools.py # Agents SDK 数学验算工具
│           ├── material_retrieval.py # 预检与 SDK 共用的授权检索服务
│           ├── chapter_material.py # 固定教材版本的章界、正文和检索范围
│           ├── slots.py # 历史槽位兼容与要求合并
│           ├── data_approvals.py # SQL 确认快照、期限与回执
│           └── question_gen.py # SDK 命题、草稿解析与题目校验
├── alembic/             # 数据库迁移
│   └── versions/n9a0b1c23456_add_ops_runs.py # 最小运行台账增量迁移
├── scripts/             # 认证密钥、管理员及迁移审计工具；旧冒烟脚本已归档到 tools/archive
├── tests/               # 后端测试与外部服务替身
├── .env.example         # 本机开发配置模板
├── pyproject.toml       # 后端依赖
└── uv.lock              # 依赖锁文件
```

## 启动与配置

需要 Python 3.11 及以上、uv、Redis 7 及以上。以下使用 PowerShell；完整前后端启动说明见 [根 README](../README.md#启动方法)。

### 1. 启动 Redis

先启动 Docker 引擎，再从仓库根目录执行：

```powershell
docker compose up -d --wait redis
docker compose exec redis redis-cli ping
```

最后应返回 `PONG`。已有 Redis 服务时可直接使用，在下一步填写对应的 `REDIS_URL`。

### 2. 安装依赖与初始化配置

从仓库根目录进入 `backend/`，后续后端命令均在此目录执行：

```powershell
cd backend
uv sync
uv run python scripts/init_auth_secrets.py
if (-not (Test-Path app/local_secrets.py)) {
    Copy-Item app/local_secrets.example.py app/local_secrets.py
}
```

`uv sync` 同时安装 `json-repair`（生成及审核 JSON 修复）、`python-docx`、`latex2mathml`、`mathml2omml`（Word 与公式转换）。它们是当前后端运行依赖，升级后需重新同步；仓库根测试环境使用根目录自己的 `pyproject.toml` 和 `uv.lock`。Word 导出无需模型服务或 Microsoft Word。

`uv sync` 安装 `openai-agents` 0.20.x 和兼容 `httpx` 的 `openai<3` 客户端。`sdk_runtime.py` 使用 `OpenAIChatCompletionsModel`，沿用 `model_settings.py` 解析的凭据、服务地址和模型。个人凭据返回 401 或 403 且有不同的平台凭据时，可用完整的平台配置重试一次。[模型配置说明](../docs/design/模型配置来源与普通知识库流程.md)

认证初始化脚本在缺少 `.env` 时从 [.env.example](.env.example) 创建，补齐 `AUTH_JWT_SECRET` 和 `AUTH_CODE_SECRET`，保留已有合法值且不打印。占位模型配置只在文件缺失时复制；账号密码登录无需真实模型凭据。

用编辑器检查 `.env`：

| 配置 | 本机开发说明 |
| --- | --- |
| `APP_ENV`、`TURNSTILE_ENABLED` | `development`、`false`，仅回环请求可跳过人机验证 |
| `DATABASE_URL` | 默认 `sqlite:///./data/mathcraft.db` |
| `REDIS_URL` | 默认 `redis://127.0.0.1:6379/0` |
| `DEEPSEEK_API_KEY` | 可选部署默认 Key；用户也可登录后保存个人配置 |
| `AGENT_MODEL_CONCURRENCY` | 单进程内 Agents SDK 与普通对话模型客户端共享的请求并发上限，默认 `8`。修改后需重启后端 |
| `SMTP_*` | 使用邮箱验证码、找回密码或绑定邮箱时填写 |
| `CHROMA_DIR`、`UPLOAD_DIR`、`OCR_DIR`、`AVATAR_DIR` | 默认位于 `backend/data/`，可改为持久化绝对路径 |

配置以 [app/config.py](app/config.py) 为准，环境变量优先于固定位置的 `backend/.env`。SQLite 相对路径按启动工作目录解析，其他存储目录相对路径以 `backend/` 为基准。修改配置后重启服务。

DeepSeek 与 MinerU 个人凭据在应用“个人中心 → API 配置”保存；嵌入、重排模型与凭据由管理员在“模型与检索”维护。部署默认值及优先级见 [模型配置说明](../docs/design/模型配置来源与普通知识库流程.md)。

后端环境模板只有本目录的 [.env.example](.env.example)，仓库根模板仅作配置入口指引。MinerU Token 不从 `.env` 读取：个人 Token 优先，没有时使用 `app/local_secrets.py` 中的 `MINERU_DEFAULT_TOKEN`，格式见 [占位样例](app/local_secrets.example.py)。旧 `MINERU_MODE`、`MINERU_API_BASE_URL`、`MINERU_API_TOKEN` 不属于当前后端配置；已有 `.env` 中这些字段不会自动迁移或覆盖个人设置。OCR 地址和解析模型仍由 `app/services/mineru.py` 固定。

平台生成模型配置通过管理员接口 `GET/PUT /api/admin/llm-settings` 维护；密钥由 `cryptography` 加密落库，个人 Key 优先于平台凭据与部署默认。主密钥在上传目录父级的 `secret.key`（默认 `backend/data/secret.key`），与 SQL 一起备份，首次并发创建不会覆盖已发布密钥。根目录与后端依赖清单均包含该加密依赖。

### 3. 迁移与创建管理员

已有数据先备份并在副本验证；旧 V2 同号迁移或来源不明的数据库须先按[迁移与验证](#迁移与验证)核对并制定修复方案，再执行以下命令。

```powershell
New-Item -ItemType Directory -Path data -Force | Out-Null
uv run alembic upgrade head
uv run python scripts/create_admin.py
```

已有数据时先按下方迁移说明备份。自定义 SQLite 路径时先创建父目录。首个管理员通过终端交互创建，账号允许英文字母、数字、下划线、点和连字符，密码为 8–64 字符且 UTF-8 不超过 72 字节；密码隐藏输入两次。已有管理员时跳过创建命令，其他账号由管理员面板开通。

### 4. 启动服务

```powershell
$mathcraftTemp = (New-Item -ItemType Directory -Path data/tmp -Force).FullName
$env:TEMP = $mathcraftTemp
$env:TMP = $mathcraftTemp
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers
```

保持终端运行，按 `Ctrl+C` 停止。上述临时目录覆盖仅影响当前终端及后端子进程，避免 Windows 默认临时目录不可写导致 Chroma 初始化或写入失败；正式索引仍保存在 `CHROMA_DIR`。Chroma 为进程内本地持久存储，无需单独启动服务。

- 后端就绪检查：`http://127.0.0.1:8000/api/health/ready`
- Swagger：`http://127.0.0.1:8000/docs`
- OpenAPI：`http://127.0.0.1:8000/openapi.json`

平台索引重建依赖进程内任务，当前使用单 worker。重启中断的资料入库或索引重建需由用户重新解析、管理员重新发起。

## 运行事件与离线评估

默认后端安装通过 `app.services.run_events` 将出题阶段元数据按 JSON 行写入标准错误流。对话出题使用业务运行 ID 关联事件与 SQL 台账。管理接口继续读取 SQL 台账。

工作负载评估报告通过 `generation_latency` 汇总实际交付单题耗时、零交付次数和 90 秒目标达成情况。

可选 `eval` extra 锁定 DeepEval 4.3.7。版本 1 数据集支持 `qa`、`generation`、`agent` 和 `conversation`；隔离采集可记录 Agent、模型和工具轨迹，以及多轮消息与运行的关联。标注工具调用可做确定性比较，语义指标通过显式指定的 OpenAI 裁判评分。采集标记不执行自动脱敏，裁判会收到评分内容。操作与报告边界见[运维后台运行手册](../docs/operations/运维后台运行手册.md#运行离线评估)。

### 外部 AI 读取出题轨迹

预约需要后端安装 `eval` 可选依赖。可在 `backend/` 执行 `uv sync --extra eval`，并使用该环境启动服务。将会话所有者登录 MathCraft 后取得的 `access_token` 和已有出题会话的 ID 分别放入环境变量 `MATHCRAFT_ACCESS_TOKEN` 和 `MATHCRAFT_SESSION_ID`，再运行以下 PowerShell 示例。

```powershell
$base = 'http://127.0.0.1:8000/api'
$session = "$base/chat/sessions/$env:MATHCRAFT_SESSION_ID"
$headers = @{ Authorization = "Bearer $env:MATHCRAFT_ACCESS_TOKEN" }
$trace = Invoke-RestMethod -Method Post -Uri "$session/question-traces" -Headers $headers

$requestId = [guid]::NewGuid().ToString()
$body = @{ request_id = $requestId; mode = 'generate'; message = '请根据当前教材出一道计算题' } | ConvertTo-Json
$reply = Invoke-RestMethod -Method Post -Uri "$session/messages" -Headers $headers -ContentType 'application/json; charset=utf-8' -Body $body
$snapshot = Invoke-RestMethod -Uri "$base/question-traces/$($trace.trace_id)" -Headers $headers
$snapshot | Select-Object trace_id, run_id, status
```

保存 `trace_id` 以便再次读取。查询 `armed` 或 `running` 时可稍后重复 GET；聊天响应丢失时，可用原 `request_id` 查询 `GET /api/chat/sessions/{session_id}/requests/{request_id}`。需要跟踪下一轮时，在发送下一条出题消息前重新预约。过期、并发重试与阶段树重建见[出题轨迹设计](../docs/design/运行事件与离线评估设计.md#外部-ai-预约与回放)。

## 最小运行台账基础

管理员可通过 `/api/admin/ops/overview`、`/api/admin/ops/runs` 和 `/api/admin/ops/runs/{run_id}` 查询概览、列表及详情。V2 查询支持 UTC 受理时间筛选和分页，台账不可读或结构不兼容时返回 `503 OPS_DATA_UNAVAILABLE`。[V2 接口设计](../docs/design/运维查询V2接口与查询设计.md)

运维台账迁移 `n9a0b1c23456` 接在主线汇合节点 `m8f9a0b12345` 后，按现有备份与副本验证流程升级后创建空表，不回填旧批次。非空台账拒绝降级，以免静默丢失历史。

`RunLedger.accept` 默认使用自己的短事务，也可参加调用方事务；`start/fail/cancel/unknown` 使用短事务，`complete_in_transaction` 只参加调用方已有事务。`persist_batch` 在提交前 flush 业务行并写入完成记录，批次与完成事实一起提交。只有实际出题受理才创建记录，澄清或答疑不会创建。单 worker 下重叠会话消息返回 `CHAT_BUSY/409`；检查点确认取消才记录 canceled。

字段、事务与剩余中断边界见 [运行台账基础](../docs/design/运维后台运行台账基础.md)、[入口接入](../docs/design/运维后台出题入口接入.md)。正常关闭只封口本进程登记的在途 ID；单实例、单 worker 启动时在同一事务中收束中断的聊天会话及请求，将未终结的对话台账记为 `unknown` 和 `EXECUTION_INTERRUPTED`。历史 `parameterized` 台账保留原有值和记录。管理员查询与 V2 前端已接入；HTTP 契约见 [API 文档](../docs/api.md)。

## 对话、生成与 Word 导出

`POST /api/chat/sessions/{session_id}/messages` 接收三种产品模式 `generate`、`qa`、`data` 和历史创新会话的 `creative`。普通闲聊可在当前会话直接回答。SDK 按模式向模型提供教材与附件读取、出题条件、答疑或数据工具。`chat.py` 按当前用户、会话及本轮来源确定可用材料，领域服务检查权限、来源版本、难度配额和查重结果，再提交题目与批次。

通过 `POST /api/chat/sessions` 发送 `{"mode":"generate","source":"attachment"}` 或 `{"mode":"qa","source":"attachment"}` 可独立使用附件。教材会话成对传入 `bank_id` 和 `document_id`，省略 `source`。本轮上传默认优先用附件，要求“结合教材和附件”时保留教材绑定。后续可在同一会话点名历史文件。数据管理可单独传 `{"mode":"data"}`。

仅用附件时，题目、批次和运行的两个教材字段均为 `null`，即使会话原先绑定了教材。教材撤权后，受限历史只展示数据管理和独立附件消息，教材与混合轮次的结果仍受权限校验。详见[对话附件设计](../docs/design/Agent%20对话附件设计.md)。

出题、原题缺额确认和请求恢复均通过聊天。原题不足时，用户在原会话选择只交付可用原题或用变式补齐。`GET /api/chat/sessions/{session_id}/requests/{request_id}` 查询本轮状态和已提交结果，暂停时将同一 `request_id` 发送到 `POST /api/chat/sessions/{session_id}/cancel`。

旧接口 `POST /api/generate`、`POST /api/generate/start`、`GET /api/generate/requests/{request_id}`、`GET /api/generate/progress/{task_id}` 和 `POST /api/generate/cancel/{task_id}` 已退役。

按章请求由 SDK 提取逐章约束并规划，后端从固定的已发布原文核验章界和母题库存，校验并冻结计划，再在各章的范围内审核和补题。全书请求需要可核验的完整章目录。各组可使用不同取材方式，证明题以独立的 `proof` 类型参与出题、覆盖统计、组卷、批阅和导出。

出题、知识答疑和数据管理由服务端意图分发，共享 SDK Runner。出题先收集自然语言要求，再根据候选审核结果决定取材和补题。详情见[通用 Agent 工作流设计](../docs/design/通用Agent工作流设计.md)。

`GET /api/generate/batches/latest` 读取最近已提交批次。旧批次已保存的 `chapter_delivery` 可从请求状态、助手历史和最近批次读回。新请求把章节作为普通范围，不再生成分章报告。通用 `GET /api/questions` 可按 `batch_id` 读取题目及其目标章节和实际取材方式。清空走 `POST /api/questions/batch-delete`，沿用题目权限与引用保护。

数据工具可查询授权实体或提供写操作预览。`chat_approvals` 将逐项目标 ID、版本、预期原值、新值、账号、会话、原任务和五分钟有效期保存在 SQL 中。确认先核验整批目标，冲突拒绝整批；业务写入、首次决定和绑定具体消息的回执在同一事务提交。预览与回执区分取消收藏、移除组卷记录、整卷删除和改名，并说明历史保留影响。`GET /api/chat/sessions/{session_id}/confirm/{confirm_id}` 只读恢复原任务回执；历史消息从自己的 `mode`、`data_receipt_json` 恢复 `mode=data` 和 `data_receipt`，不依据会话当前模式推断。重复确认返回首次结果，升级前的有效 Redis 凭证可在原期限内续接。[通用 Agent 工作流设计](../docs/design/通用Agent工作流设计.md)

`POST /api/export/docx` 要求登录，接收题目内容、标题、题型顺序及答案／解析开关，返回 DOCX 文件；只转换本次提交内容，不查询题库、保存试卷或调用模型。正文按题型分组、全卷连续编号，公式转 OMML，转换失败保留公式文本。字段限制、异常和验收标准见 [Word 导出说明](../docs/design/题目Word导出与公式呈现.md)，完整接口入口见 [API 文档](../docs/api.md)。

## 迁移与验证

已有部署升级前备份 SQLite、Chroma 与文件目录，先在受控副本迁移并审计，再在维护窗口升级目标库。SQLite 备份需包含已提交的 WAL 数据，可使用 backup API；SQL 备份不包含向量、上传原件、OCR、头像或 Redis。

前向迁移 `retiregen20261204` 仅删除 `generation_tasks` 和 `generation_shortages`，保留题目批次、题目、聊天状态及 `ops_runs` 历史数据。未完成的旧参数任务通过聊天重新发起。Alembic 降级只重建空表，已删除的任务须使用升级前备份恢复。

历史 ACID 迁移 `j5e6f7a8b901` 增加试卷关闭与历史快照字段、持久出题任务及删除操作记录。出题任务表已由后续迁移退役。完整边界见 [数据一致性与故障恢复设计](../docs/design/数据一致性与故障恢复设计.md)。

迁移链保留正文证据版本 `j5e6f7a89012` 和出题运行版本 `k6f7a8b90123`，通过 `m8f9a0b12345` 与 ACID 分支汇合，再应用台账迁移 `n9a0b1c23456`。旧 V2 曾用与 ACID 相同的 `j5e6f7a8b901` 创建台账；已使用旧迁移或来源不明的数据库不得直接升级或仅覆盖版本标记，须先按[台账兼容性说明](../docs/design/运维后台运行台账基础.md#旧-v2-同号迁移的部署兼容性)核对结构与数据并制定修复方案。

当前唯一迁移头 `usage20261217` 新增 `model_prices`、`model_usage` 两张空表，原有记录不回填。批量账号、连接测试和计价说明见[管理后台设计](../docs/design/管理后台账号与模型用量设计.md)。前一版 `personalquestions20261214` 接续 `chatmaterial20261214`。题目、批次和运行允许成对空来源，旧记录保留原绑定，历史消息的 `attachment_only` 默认为 false。题目、批次或运行中只要有一条未绑定教材，就拒绝回退本次迁移。存在无教材会话时，前一版本也拒绝降级。

`chatmaterial20261214` 接在 `modeldiag20261211` 之后，将会话的题库与文档改为成对可空。此前的 `datareceipts20261208` 接在查询快照迁移 `dataresults20261208` 之后，仅向 `chat_messages` 添加可空 `mode`、`data_receipt_json`；旧消息原样保留，不推断旧回执的消息关联。其前继 `chatcontext20261207`、`chaptergen20261207`、`retiregen20261204` 沿用唯一迁移主线。`s4f5a6b78901` 汇合聊天请求状态迁移 `q2d3e4f56789` 与个人 DeepSeek Base URL 迁移 `r3e4f5a67890`。后者为 `user_model_settings` 增加可选字段 `deepseek_base_url`，已有设置行的该字段初始为 `NULL`。两条迁移均从 `p1c2d3e45678` 分出，该版本汇合 main 的生成取消迁移 `o0b1c2d34567` 与 agent 的平台模型迁移 `j5f6g7h8i900`。空库及来自上述任一分支的数据库均使用 `uv run alembic upgrade head` 升级。

在 `backend/` 目录执行以下命令。`heads` 列出当前检出代码的迁移头，`current` 显示配置所指数据库已应用的迁移版本。升级完成后，两者应显示同一个版本。

```powershell
uv run alembic heads
uv run alembic current
```

以下示例在独立 PowerShell 终端、`backend/` 目录执行。将示例绝对路径替换为实际副本路径，确认环境变量指向副本后再执行迁移：

```powershell
$env:DATABASE_URL = 'sqlite:///C:/mathcraft-backup/mathcraft.db'
uv run alembic upgrade head
uv run python scripts/auth_migration.py audit --operator-confirmed --database 'C:/mathcraft-backup/mathcraft.db'
```

审计为只读，检查版本、结构和账号约束。完成后关闭该终端，避免副本地址影响正常启动；详细边界见 [账号与迁移设计](../docs/implementation/账号系统整合与审查修复.md)。

生产需设置 `APP_ENV=production`、`TURNSTILE_ENABLED=true`，补齐 Cloudflare 站点配置，关闭开发账号并清空开发账号字段。服务器通过 SSH 连接；同一部署保持认证密钥一致，不在每次启动时重新生成。

## 常见问题

- **认证配置不可用**：确认两项认证密钥已初始化。本机使用 `APP_ENV=development`、`TURNSTILE_ENABLED=false` 并按上述回环地址启动；生产需要完整 Turnstile 配置。环境变量可覆盖 `.env`。
- **邮箱功能不可用**：配置 SMTP；人机验证开关不替代邮件验证码或邮件服务。
- **删除资料提示 `DATABASE_BUSY` 或 `DELETION_PENDING`**：删除先预热 Chroma，再登记持久删除意图；短暂写锁有限重试。意图提交后资源进入 `deleting`，部分清理失败可重试，启动时也会继续恢复。只有完整清理成功才返回 204，不能根据零切片计数跳过向量清理。
- **删除资料时全文索引报 `SQLITE_CANTOPEN / 14`**：这不是写锁错误。SQLite 连接已配置 `temp_store=MEMORY`，避免 FTS5 临时结构依赖进程临时目录；数据库及 WAL 仍保存在磁盘。更新后须重启后端，临时结构较大时会增加内存占用。该设置不能修复数据库自身路径不可访问的问题。
- **Chroma 报 `code 14` 或向量写入失败**：除数据路径权限外，检查启动进程的 `TEMP/TMP` 能否实际创建文件；目录存在或权限标志显示可写，不代表文件操作一定成功。临时目录故障也可能表现为元数据段 compaction 失败，且心跳和嵌入探测仍正常。Windows 可在 `backend/` 启动前为当前终端指定可写目录：

```powershell
$mathcraftTemp = Join-Path (Get-Location).Path 'data/tmp'
New-Item -ItemType Directory -Path $mathcraftTemp -Force | Out-Null
$env:TEMP = $mathcraftTemp
$env:TMP = $mathcraftTemp
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers
```

覆盖仅影响当前终端及随后启动的子进程。旧索引与失败重建集合不会自动回收，清理前核对活动、在建及仍在使用的索引版本，具体见 [设置与索引设计](../docs/design/设置拆分与保存反馈设计.md)。

## 开发检查

在 `backend/` 执行：

```powershell
uv sync --group dev
uv run pytest -q
uv run ruff check app tests
```

测试使用临时 SQLite、每测试独立 fakeredis 和假 SMTP、Turnstile、模型服务，夹具禁止外部网络，不连接或清空本机 Redis。接口变更后同步根 `openapi.json` 和 [API 文档](../docs/api.md)，生成命令见 [协作约定](../AGENTS.md)。

开发依赖包含 `pytest-xdist`，可使用 `uv run pytest -n 4 --dist loadfile` 并行执行。已退役的 G0 测试位于 `tools/ops_g0/tests/`，已移出当前应用默认套件；两份旧登录冒烟脚本位于 `tools/archive/legacy-smoke/`，仅供历史参考。当前验证范围见[测试与持续集成](../docs/测试与持续集成.md)。

## 相关文档

- [根 README](../README.md)、[前端说明](../frontend/README.md)：项目介绍与前后端启动。
- [API 文档](../docs/api.md)、[OpenAPI 契约](../openapi.json)：完整接口。
- [智能体对话与任务设计](../docs/design/对话四模式与主线整合.md)：消息模式、图片校验、数据操作确认及会话权限边界。
- [出题审核](../docs/design/出题审核中间件设计.md)、[Word 导出与公式呈现](../docs/design/题目Word导出与公式呈现.md)：草稿解析、JSON 修复、DOCX 契约与公式降级。
- [账号与权限](../docs/implementation/账号系统整合与审查修复.md)、[知识库说明](../docs/design/知识库模块说明.md)、[模型配置](../docs/design/模型配置来源与普通知识库流程.md)：功能与配置边界。
- 后台方案：[系统方案说明](../docs/design/运维后台系统方案说明.md)、[模块说明](../docs/design/运维后台模块说明.md)、[运行台账基础](../docs/design/运维后台运行台账基础.md)、[入口接入](../docs/design/运维后台出题入口接入.md)和[查询 V2](../docs/design/运维查询V2接口与查询设计.md)。台账覆盖对话出题，管理员查询与 V2 前端继续读取历史记录。
- 出题阶段事件与独立裁判评估见[运行事件与离线评估设计](../docs/design/运行事件与离线评估设计.md)和[运维后台运行手册](../docs/operations/运维后台运行手册.md)。
- 生产容器的配置挂载、迁移及管理员初始化见[部署说明](../deploy/README.md)。
