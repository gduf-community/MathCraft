# MathCraft — 数学智能教学平台

MathCraft 面向教师与学生，提供题库协作、文档解析与检索、智能出题、组卷发布、学生作答和 AI 批卷。后端使用 FastAPI，前端使用 React 19 + TypeScript + Vite，数据存储采用 SQLite、Redis 与 Chroma。

- 教师：管理题库与学习空间，上传教学资料，出题、组卷、发布试卷和催交。
- 学生：加入学习空间，作答、查看获准公开的解析，收藏题目。
- 管理员通过 [管理控制台](docs/design/管理后台账号与模型用量设计.md) 批量开户和启停账号，查看出题运行、Token 用量和预估费用，维护模型单价、嵌入与重排配置及向量索引。平台大语言模型设置页暂未开放。

文档支持 PDF、DOCX、XLSX、Markdown 和 TXT；扫描 PDF 通过 MinerU OCR 解析，提供按原书小节组织的简化稿和保留教材题目的原文段落。已校验的解析缓存可结合目录、原页书眉及正文恢复缺失章标题，保留原文段落编号。检索采用向量与全文混合召回、重排，出题与批卷使用 DeepSeek。

PDF 解析保留文本到原 PDF 物理页的可靠对应关系。支持视觉的对话模型可在出题或答疑时按需查看原页核对公式；本轮转录修正保留依据，不自动改写知识库。

对话工作台提供「出题模式」「知识答疑」「数据管理」三个入口，也可以直接闲聊。出题时可用文字指定取材方式、总量或逐章最低量，以及题型和低、中、高难度；未指定的题量与难度可结合材料自动规划。历史快速出题与创新会话可接续原消息、附件和待确认事项。审核合格的题目进入预览，可勾选导出 Word 并设置答案和解析的位置。

教材原文提供可核验的原题和母题，简化稿辅助定位知识点。需求规划与出题策略由两个独立 Agent 承担，支持按真实章界分配配额，并根据审核结果补缺。系统目录不完整时，可依据正文标题、小节及可靠页码定位临时章节范围，结果说明尚未确认的全书覆盖。证明题是独立题型。原题缺额可选择只收可用原题或确认用变式补齐。规划和续接规则见[出题需求规划与配额设计](docs/design/出题需求规划与配额设计.md)。

[通用 Agent 工作流设计](docs/design/通用Agent工作流设计.md)说明三种模式的分发、完成条件和历史恢复。

数据管理无需选择文档，已选文档也不自动限制授权数据查询范围；旧数据会话的文档失效后仍可恢复数据管理。

出题和知识答疑可以只用教材、只用会话附件，或按要求结合两者。未选教材也能上传附件，在原会话中可直接追问“再来五道”或点名文件。仅用附件生成的题目归本人，可预览、收藏、修订、组卷和导出。教材撤权后仍可继续使用本人的独立附件内容。详见[对话来源与权限](docs/design/对话四模式与主线整合.md)。

学习空间用于管理成员、发布试卷和查看作答。打开空间不会切换聊天的资料来源。要查空间或作答记录，请使用数据管理；要讲解某份试卷，请在知识答疑中上传附件或选择相应文档。

试卷支持关闭和恢复作答，删除后保留已有作答与成绩。预览清空只删除可清理的题目并保留会话。学习空间可在停止作答后移除尚无作答记录的发布；已有作答保留历史入口。删除未完成的题库与资料在管理页提供继续清理入口。

新出题只通过聊天写入运行台账。管理员可在运维 V2 的概览、运行列表和详情中查询对话出题及历史参数化记录。台账不可用时查询返回 503，不回退演示数据。范围、字段和交接见[运维查询 V2](docs/design/运维查询V2接口与查询设计.md)。

对话出题的规划、检索、审核和交付耗时见[出题链路设计](docs/design/出题解题链路改造与模型接入设计.md)。

外部 AI 客户端可在发送出题消息前预约本轮轨迹，凭返回的 `trace_id` 回放已采集的阶段，并关联实际交付的题目。调用示例见[后端接入说明](backend/README.md#外部-ai-读取出题轨迹)。

新出题采用 AI 审题、独立求解与工具验证、按错误依据修复，再由一轮终稿检查修复核对成品并执行本地校验，最多并行处理三道候选。验证范围与异常边界见[出题审核设计](docs/design/出题审核中间件设计.md)。

## 目录结构

以下列出主要源码、配置与文档入口：

```text
MathCraft/
├── .github/                  # CI、发布工作流及发布门禁脚本
├── backend/                  # FastAPI 后端
│   ├── app/                  # 接口、数据模型、业务服务与离线评估
│   ├── alembic/              # 数据库迁移
│   ├── scripts/              # 配置初始化与账号管理
│   ├── tests/                # 后端测试与隔离页面联调辅助
│   └── README.md             # 后端配置、迁移与排错
├── frontend/                 # React + TypeScript 前端
│   ├── src/                  # 页面、组件、API 与状态管理
│   ├── build.mjs             # Vite 生产构建入口
│   └── README.md             # 前端开发说明
├── docs/                     # API、设计与维护文档
│   ├── api.md                # API 索引
│   ├── 测试与持续集成.md     # 测试范围与 CI 维护说明
│   ├── design/               # 功能与架构设计
│   │   └── admin-ui/         # 管理控制台画板预览
│   ├── requirements/         # 产品需求、功能规格与待定讨论
│   ├── implementation/       # 实施、交接与历史验收
│   ├── research/             # 调查与评估
│   ├── reference/            # 参考清单
│   ├── operations/           # 运维手册
│   └── archive/              # 已失效方案归档
├── tools/                    # 文档生成与维护工具
│   ├── archive/              # 失效脚本历史归档，不用于当前验收
│   └── ops_g0/               # 已退役的 G0 工具和独立测试
├── apps/desktop/             # 桌面客户端预留目录
├── packages/contracts/       # 共享契约预留目录
├── deploy/                   # 生产 Compose、镜像、Nginx、备份和升级入口
├── compose.yaml              # 本地 Redis 容器
├── pyproject.toml            # 仓库级依赖与检查配置
├── openapi.json              # 接口契约
├── AGENTS.md                 # 协作约定
└── STUBS.md                  # 开发演示与历史替身说明
```

## 启动方法

Linux amd64 服务器请按[容器部署与 JumpServer 运维](deploy/README.md)使用 GitHub Actions 在版本标签推送后发布的 GHCR 镜像。部署包的 version.env 复制为同目录 .env，提供必填的 MATHCRAFT_VERSION。默认入口为宿主机 `127.0.0.1:18080`，对外需 HTTPS。

生产部署同时启动每日备份服务。已有实例使用新部署包内的 [upgrade.sh](deploy/upgrade.sh) 在迁移前停写备份，首次安装和恢复见[备份说明](deploy/BACKUP.md)。

以下本地命令以 PowerShell 为例。先在终端进入仓库根目录，即包含 `compose.yaml`、`backend/` 和 `frontend/` 的目录；Redis、后端、前端按顺序启动。

### 1. 准备环境

安装 Python 3.11 及以上、uv、Node.js 22.13 及以上的 22.x 版本或 Node.js 24 及以上（含 npm），以及 Docker 与 Compose v2。Windows 使用 Docker Desktop 的 Linux 容器引擎，并先启动 Docker Desktop；已有 Redis 7 及以上服务时可直接使用。

```powershell
python --version
uv --version
node --version
npm --version
docker compose version
```

模型出题、向量检索与 OCR 需要访问相应外部服务，并配置凭据。

### 2. 启动 Redis

在仓库根目录执行：

```powershell
docker compose config --quiet
docker compose up -d --wait redis
docker compose exec redis redis-cli ping
```

最后一条命令应返回 `PONG`。默认监听 `127.0.0.1:6379`，数据保存到 Docker 命名卷。若端口已被现有 Redis 占用，直接使用该服务，并在下一步配置对应的 `REDIS_URL`。

### 3. 安装后端依赖并初始化配置

在同一终端进入 `backend/`：

```powershell
cd backend
uv sync
uv run python scripts/init_auth_secrets.py
if (-not (Test-Path app/local_secrets.py)) {
    Copy-Item app/local_secrets.example.py app/local_secrets.py
}
```

出题中的符号计算与精确验算依赖 `SymPy`。出题 JSON 修复依赖 `json-repair`，对话图片实际格式校验依赖 `Pillow`，Word 导出依赖 `python-docx`、`latex2mathml` 和 `mathml2omml`，由上述 `uv sync` 安装。升级时需重新同步依赖；仓库根环境与后端独立环境分别由各自的 `pyproject.toml`、`uv.lock` 管理，使用哪个环境就同步哪个环境。导出在本地生成文档，无需模型调用或安装 Microsoft Word。

对话使用 OpenAI Agents SDK 0.20.x，通过兼容 Chat Completions 的模型服务运行。后端用当前账号的模型配置调用 SDK，题库权限、审核、任务和 SQL 审批由 MathCraft 管理。[对话与任务设计](docs/design/对话四模式与主线整合.md)

初始化脚本在缺少 `backend/.env` 时从 `.env.example` 创建，生成两项独立的认证密钥；已有合法密钥会保留，且不会打印。随后用编辑器打开 `backend/.env`，确认以下配置：

| 配置 | 本机开发填写方式 |
| --- | --- |
| `APP_ENV` | `development` |
| `TURNSTILE_ENABLED` | `false`，仅实际回环请求可跳过人机验证 |
| `DATABASE_URL` | 默认 `sqlite:///./data/mathcraft.db` |
| `REDIS_URL` | 默认 `redis://127.0.0.1:6379/0`，与上一步的服务一致 |
| `AUTH_JWT_SECRET`、`AUTH_CODE_SECRET` | 由初始化脚本生成，保留生成值 |
| `DEEPSEEK_API_KEY` | 可填部署默认 Key，也可登录后在“个人中心 → API 配置”保存个人 Key |
| `AGENT_MODEL_CONCURRENCY` | 单进程内 Agents SDK 与普通对话模型客户端共享的请求并发上限，默认 `8`。修改后需重启后端 |
| `MINERU_PROXY_URL` | MinerU 专用 HTTP(S) 代理，留空时使用 HTTPX 自动代理 |
| `SMTP_*` | 使用邮箱验证码登录、找回密码或绑定邮箱时配置 |

上述复制命令仅在缺少 `app/local_secrets.py` 时创建占位配置，已有文件保留。首次账号密码登录无需真实模型凭据，使用模型功能前再配置对应服务。

已有 `.env` 不会被模板覆盖，需手动核对开发开关。后端环境配置以 [backend/app/config.py](backend/app/config.py) 为准，进程环境变量优先于固定位置的 `backend/.env`；修改后需重启后端。唯一可复制的后端环境模板为 [backend/.env.example](backend/.env.example)，根 [.env.example](.env.example) 仅作配置入口指引，当前前后端均不读取根 `.env`。

MinerU Token 在“个人中心 → API 配置”保存，个人配置优先；部署默认 Token 使用 `app/local_secrets.py` 的 `MINERU_DEFAULT_TOKEN`。旧 `MINERU_MODE`、`MINERU_API_BASE_URL`、`MINERU_API_TOKEN` 不生效，已有本机文件不会自动迁移。嵌入和重排模型仍由管理员“模型与检索”维护。

`MINERU_PROXY_URL` 留空时使用 HTTPX 自动模式（`trust_env=True`），遵循 `HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY` 等标准进程代理变量。未设置进程代理变量时使用 Windows 系统手动代理及其排除域名。`NO_PROXY` 按 HTTPX 自动模式生效。没有适用的代理时由应用直接连接，TUN 流量由系统路由。显式填写 `http://` 或 `https://` 代理 URL 后，MinerU 的探测、申请上传链接、上传、轮询和结果下载均通过统一 HTTPX 客户端使用该代理，优先于进程及系统代理，不受 `NO_PROXY` 影响。代理请求失败时不会自动回退到直连。代理 URL 可能含凭据，避免打印或分享配置值。

平台生成模型凭据支持管理员接口 `/api/admin/llm-settings`，使用 `cryptography` 加密保存。调用优先使用个人 Key，其次为平台凭据，最后为部署默认；个人 Key 被模型服务拒绝时可回退平台配置。加密主密钥位于上传目录父级的 `secret.key`（默认 `backend/data/secret.key`），备份数据库时一并备份该文件。

### 4. 迁移数据库并创建首个管理员

已有数据应先备份并在副本验证；若曾使用旧 V2 同号迁移或来源不明，须先按[后端迁移说明](backend/README.md#迁移与验证)核对并制定修复方案。完成核验后继续在 `backend/` 执行：

```powershell
New-Item -ItemType Directory -Path data -Force | Out-Null
uv run alembic upgrade head
uv run python scripts/create_admin.py
```

按提示输入登录账号、显示名称和两次密码。账号可使用英文字母、数字、下划线、点和连字符；密码为 8–64 字符，UTF-8 不超过 72 字节，输入时隐藏。管理员只需首次创建，已有管理员时跳过最后一条命令；脚本不会覆盖已有账号。

本次升级需迁移至 `usage20261217`，新增模型单价和用量快照表。自定义 SQLite 路径时，先创建对应父目录；备份需包含 WAL 已提交数据，可使用 SQLite backup API，具体见 [后端说明](backend/README.md)。

### 5. 启动后端

仍在 `backend/` 执行，并保持该终端运行：

```powershell
$mathcraftTemp = (New-Item -ItemType Directory -Path data/tmp -Force).FullName
$env:TEMP = $mathcraftTemp
$env:TMP = $mathcraftTemp
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-proxy-headers
```

上述 PowerShell 启动方式为当前终端及后端子进程指定本地临时目录，避免 Windows 默认临时目录不可写时导致 Chroma 初始化或向量写入失败。Chroma 使用进程内本地持久存储，无需另外启动向量数据库服务；临时目录不替代 `CHROMA_DIR` 中的正式索引。

调整 `MINERU_PROXY_URL` 或标准代理环境变量时，先按 `Ctrl+C` 停止后端。修改 `backend/.env` 中的专用代理，或在启动后端的终端中更新进程环境变量，再从 `backend/` 重新运行上述命令。

启动后可访问：

- 后端就绪检查：`http://127.0.0.1:8000/api/health/ready`
- Swagger 接口文档：`http://127.0.0.1:8000/docs`

索引重建使用进程内任务，当前按单进程部署，保留 `--workers 1`。

### 6. 启动前端并登录

新开一个终端，从仓库根目录执行：

```powershell
cd frontend
npm install
node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5173 --strictPort
```

打开 `http://127.0.0.1:5173`，使用刚创建的管理员账号选择“密码登录”。前端将 `/api` 和 `/media` 请求代理到后端的 8000 端口；端口占用时退出，不自动换端口。

前端隔离项目环境文件，根 `.env` 和 `frontend/.env` 均不会被 Vite 加载；自定义公开 API 地址需在开发启动或构建前通过进程环境变量 `VITE_API_BASE_URL` 注入。监听地址与端口使用上述命令行参数，开发代理目标由 `frontend/vite.config.ts` 定义；`VITE_*` 会进入浏览器代码，不得放入凭据。详见[前端配置说明](frontend/README.md#构建与检查)。

教师、学生账号由管理员开通。个人 DeepSeek Key 和 MinerU Token 在“个人中心 → API 配置”配置，当前聊天工作台在个人 DeepSeek Key 未配置时提示打开设置；平台嵌入、重排模型由管理员在“模型与检索”配置。嵌入模型或服务地址变更后，需重建索引才能应用。

部署默认的硅基流动与 MinerU 凭据配置方式见 [模型配置说明](docs/design/模型配置来源与普通知识库流程.md)，占位格式见 [local_secrets.example.py](backend/app/local_secrets.example.py)。

### 7. 日常启动与停止

首次初始化完成后，只需启动 Redis，并分别在 `backend/`、`frontend/` 运行上述服务命令。依赖变更后重新安装，数据库结构变更后重新执行迁移。

前后端各在对应终端按 `Ctrl+C` 停止。Redis 在仓库根目录管理：

```powershell
docker compose stop redis       # 暂停
docker compose up -d --wait redis # 恢复
docker compose down             # 移除容器，保留数据卷
```

默认运行数据位于 `backend/data/`，包括 SQLite、上传原件、OCR 结果、头像与 Chroma 索引；Redis 数据另存在 Docker 卷中。日常停止不要给 `down` 添加 `-v`，该参数会删除数据卷。

Agent 对话支持上传 PDF、DOCX、Markdown 和 PNG、JPEG、WebP 图片。历史对话可以下载原件，答疑和出题可引用同一对话的文档。原件默认保存在 `backend/data/chat_attachments/`，可用 `CHAT_ATTACHMENT_DIR` 配置，备份 SQLite 时同步备份该目录。

### 常见启动问题

- 登录按钮显示“认证配置不可用”：确认认证密钥已初始化，开发配置为 `APP_ENV=development`、`TURNSTILE_ENABLED=false`，按上述回环地址与 `--no-proxy-headers` 启动，然后重启后端、刷新页面。检查启动环境变量是否覆盖 `.env`。
- 前端请求失败：确认后端 8000 端口和 Redis 均已启动；邮件、向量、OCR 等依赖的状态可从健康检查查看。
- MinerU 下载结果时出现 `ConnectError` 或 TLS EOF：检查代理对结果 CDN 域名的分流和连通性。MinerU API 连通只验证 API 域名，详见 [扫描 PDF 云端 OCR 策略](docs/design/扫描PDF云端OCR策略.md)。
- Chroma 在 Windows 报 `code 14`：核对启动进程的 `TEMP/TMP` 是否可写，处理步骤见 [后端说明](backend/README.md)。
- 删除资料提示 `DATABASE_BUSY` 或 `DELETION_PENDING`：短暂写锁会有限重试；已登记删除的资源进入不可用状态，重试或重启后继续清理，见 [删除与恢复边界](docs/design/数据一致性与故障恢复设计.md)。
- 删除资料的全文索引清理出现 `SQLITE_CANTOPEN / 14`：更新后重启后端以应用 SQLite 内存临时存储配置；数据库与 WAL 仍保存在磁盘。该错误与写锁竞争分别处理，见 [后端排错说明](backend/README.md#常见问题)。

生产部署需设置 `APP_ENV=production`、`TURNSTILE_ENABLED=true` 并配置 Cloudflare 站点信息，关闭开发账号能力，配置持久化路径与备份。服务器通过 SSH 连接，部署前按 [后端迁移说明](backend/README.md#迁移与验证) 完成备份、迁移与审计。

### 可选离线评估

[真实链路评估](docs/operations/运维后台运行手册.md#运行真实链路评估)默认连接 DeepSeek 和 SiliconFlow 官方地址。仅可通过进程变量 `MATHCRAFT_EVAL_DEEPSEEK_BASE_URL`、`MATHCRAFT_EVAL_SILICONFLOW_BASE_URL` 分别覆盖，普通后端地址配置不生效。

可选 `eval` extra 锁定 DeepEval 4.3.7，支持知识答疑、出题、Agent 执行轨迹和多轮对话评估。获准样本可做工具调用的确定性比较，语义指标需显式指定 OpenAI 裁判。采集、评分与数据边界见[运维后台运行手册](docs/operations/运维后台运行手册.md#运行离线评估)。

## 开发检查

后端在 `backend/` 执行；测试使用临时 SQLite、进程内 fakeredis 和外部服务替身，夹具禁止外部网络，不连接或清空本机 Redis：

```powershell
uv sync --group dev
uv run pytest -q
```

开发依赖包含 `pytest-xdist`，可使用 `pytest -n 4 --dist loadfile` 并行执行。当前测试范围与隔离说明见[测试与持续集成](docs/测试与持续集成.md)。

前端在 `frontend/` 执行：

```powershell
npm run typecheck
npm run lint
npm run build
```

## 文档入口

- [后端说明](backend/README.md)、[前端说明](frontend/README.md)：开发、配置与排错。
- [API 文档](docs/api.md)、[OpenAPI 契约](openapi.json)：接口与数据字段。
- [数据一致性与故障恢复设计](docs/design/数据一致性与故障恢复设计.md)：关闭与历史作答、任务持久化、删除恢复及缓存完整性。
- [账号与权限](docs/implementation/账号系统整合与审查修复.md)、[认证与账号安全](docs/implementation/登录视觉恢复与历史前端对照.md)。
- [模型配置](docs/design/模型配置来源与普通知识库流程.md)、[知识库](docs/design/知识库模块说明.md)。
- [智能体对话与任务设计](docs/design/对话四模式与主线整合.md)、[出题审核](docs/design/出题审核中间件设计.md)、[Word 导出](docs/design/题目Word导出与公式呈现.md)。
- [出题链路优化设计](docs/design/出题质量与取材链路优化设计.md)、[需求讨论](docs/requirements/出题逻辑优化需求与设计讨论.md)、[本地问题核查](docs/research/出题与知识库问题核查-2026-11-15.md)：已确认范围、检查证据与待实现方案。
- [运维后台](docs/design/运维后台模块说明.md)、[运行手册](docs/operations/运维后台运行手册.md)、[台账基础](docs/design/运维后台运行台账基础.md)、[入口接入](docs/design/运维后台出题入口接入.md)、[前端 V2](docs/implementation/运维后台前端V2适配与联调.md)和[运行事件与离线评估设计](docs/design/运行事件与离线评估设计.md)。
- [智能体重构功能基线](docs/requirements/智能体重构功能基线.md)。
- [协作约定](AGENTS.md)。

## 许可证

本项目采用 [Apache License 2.0](LICENSE) 开源。第三方组件的许可证与声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
