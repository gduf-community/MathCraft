# DeepSeek Harness 附件机制调查

> 状态：一手资料与源码调查，非运行验收。调查日期：2026-12-08（Asia/Shanghai）。仅新增本文；未修改设计文档、代码或 AGENTS.md，未创建子 agent。本文转述官方材料，区分源码事实、推论与未证实项。

## 1. 可直接用于设计文档的结论

**当前版本的 attachment 不是仅有文本补充的机制。** 官方文档名为 Durable Attachments；类型与实现同时包含持久化图片和通用文件，浏览器上传另由 file-upload 服务负责。另一方面，**通用文件发给模型时确实被转成文本提示**：文件名、字节数、短摘要标识和当前执行环境可读的只读路径，而不是文件正文或原生 PDF 输入。必须区分“服务端存储二进制”与“模型请求采用文本表示”。[A][B][C][D][E]

**对“首次提供附件、后续按需读取”的准确结论：** 通用上传文件首次进入模型请求的是引用提示，模型需要内容时自行调用文件工具；同一 turn 的下一次工具往返、或用户的后续 turn，都会重新从当前会话 surface 派生历史。只要原消息还在 surface，附件提示仍参与请求；已读的工具结果也会继续参与历史，直至被裁剪、压缩或其他替换操作改变。因此可以借鉴“持久化原件＋首轮引用可见＋工具按需读”，**不能将它描述为“首轮自动注入 PDF 全文/预览，第二轮自动只留清单”**。[C][D][F][G][H]

**session-query 查询的是会话，不是附件内容库。** 它区分完整原始日志、当前模型 surface、已被替换的历史和仅日志事件；提供精确读取、过滤、关系追踪及可选后端全文检索。语义文本提取不展开 file/image 字节；未见其自动 OCR、解析 PDF、为上传文件建立内容索引或在后续 turn 自动重读附件。文件若先被工具读成文本并记入工具结果，该结果文本才可能被会话检索覆盖。[I][J][K]

**图片是另一条模态路径。** 图片可以成为 image 块并由支持图片的模型路由接收；纯文本路由会收到省略提示。图片超出路由预算时，可选 image-offload 组件会持久记录省略决定并改用文本与可读路径，之后可用 read_image 产生新的图片出现位置。这不是“所有图片只在首轮发送”的统一规则，也不证明通用 PDF 会被模型原生读取。[D][L][M][N]

供设计文档引用的精简表述：

> DeepSeek Harness 0.2.3-alpha.4 将原件持久化与模型输入分开：通用文件保留结构化引用，调用模型前统一投影为带只读路径的文本提示，由工具按需读取；当前上下文中的提示与已读结果会延续到后续请求，压缩则替换上下文中的旧区段。session-query 可查询原始会话事件和当前上下文，但不负责附件正文解析或自动回读。图片另走模型能力相关的多模态路径，不能据此认定已有 PDF 首轮全文或预览注入机制。[A]—[N]

## 2. 仓库、版本与网页核实

| 核实项 | 结果与边界 |
| --- | --- |
| 仓库是否存在 | GitHub 官方 REST API 返回公开仓库 deepseek-ai/deepseek-harness，默认分支 master；官方仓库与原始文件均可通过 HTTPS 读取。[O] |
| 固定源码版本 | master 在本次核实时解析为 da0d9842537f4ce472691d53ad9467eaa5a0b0a8，提交时间 2026-12-05T12:54:56Z，即北京时间 2026-12-05 20:54:56。下文源码链接均固定到该 SHA。[P] |
| 包版本与发布 | 根 package.json 为 0.2.3-alpha.4；GitHub 发布列表首项为 dsh-v0.2.3-alpha.4，发布时间 2026-12-05T14:16:33Z，即北京时间 22:16:33，是预发布。另核验该 tag 直接指向上述提交；没有把浮动 master 当作永久版本。[Q][R][S] |
| 用户给出的 attachment 链接 | 对应 docs/subsystems/attachment.md 确实存在；本次读取了固定 SHA 的全文及其类型、存储、投影源码。当前内容包含通用文件，不能沿用未标版本的“attachment 仅文本”判断。[A][B][C][E] |
| 官方子系统站点 | 用户给出的英文子系统目录返回 HTTP 200；core、session-query、compaction 的独立页面也均返回 200。该目录的 attachment 条目实际外链到 GitHub 文档；直接拼接英文站点 /attachment 返回 404，不能伪造该独立网页可用。[T][U][V][W] |
| 站点与源码的对应关系 | 网站页面作为官方入口核实；未查得网站当前部署与此 SHA 严格一致的证据。技术判断以固定 SHA 的仓库文档与实现为准。 |

证据方法：联网读取官方 GitHub REST API、raw.githubusercontent.com 源码和官方文档站；不使用第三方博客、搜索摘要或其他项目的实现补足缺失证据。web 检索工具调用未返回可用正文，实际核查通过 HTTPS 直读上述官方端点完成。未启动 Harness、未上传真实文件、未调用模型服务。

## 3. attachment、文本补充、外部资源的语义边界

| 概念 | 在该版本中可证明的语义 | 不能混同的能力 |
| --- | --- | --- |
| 通用上传文件 | FileAttachmentRef 保存 attachmentId、name、bytes；本地实现按原字节计算 SHA-256 并持久化，文件名被净化。file-upload 提供上传和会话归属的暂存回执。[B][E][G] | 不是仅存在于 prompt 的一段说明；也不等于已解析、分段、OCR 或进入模型的 PDF。 |
| 模型看到的文件提示 | FileBlock 在最终 adapter 边界统一投影为文本；有路径时要求需要内容再读，无路径时明确报告当前环境无法读取。[C][D] | 这是上传文件的请求表示，不能反推没有文件存储系统，也不能认为提示本身就是文件正文。 |
| 普通上下文/提醒 | Agent.inject 将带来源的 UserMessage 放入下一 step 队列，不唤醒空闲 driver；pre-step 可改写进入本 step 的消息。它们是 Loop 的文本/消息投递能力，不能仅凭提醒措辞认定创建了上传附件。[F] | “attachment 提醒”不是上述持久化文件链路的同义词；本文未从这些 API 推导上传、文件权限或多模态能力。 |
| 本地 @file 引用 | file-reference 提供路径补全和普通文本 mention；官方说明选择文件不会读取或附加内容，模型须调用文件工具。[X] | 路径 mention 不等于浏览器上传、附件存储或首轮正文注入。 |
| MCP 外部资源 | mcp-resources 提供按 server/URI 列举和读取；模型可见结果经 renderResourceResult 转成带来源的文本，blob 被替换成二进制占位描述。[Y] | 外部资源读取不等于用户文件上传；模型也不会因 blob 字段存在而直接收到多模态字节。 |
| 跨会话引用 | session-reference 在 pre-step 捕获来源会话的文本快照，独立 user-role 上下文包含有预算的预览；截断时可借可选 spill 后端保存完整文本并提供定位。[Z] | 这是“会话文本预览”，不是上传文件解析；它不是实时链接，也不会传播非文本用户/助手内容。 |
| 模型图片输入 | ImageBlock 引用规范化持久图片，支持图片的路由再解析成供应商请求图片；文本路由采取省略表示。[B][D][L] | 图片输入与通用 file 块不同；Files API 的 file_id 也可能只是图片运输方式，不能据其名称断定支持 PDF。 |

### 3.1 上传与持久化链路

1. file-upload 的 HTTP 路径为 /api/session/uploadFileBinary。没有 mediaType 查询参数时按通用原文件存储；有该参数时进入图片接收路径。这是实有传输和存储链路，并非由 attachment 这个名字推测出来。[G]
2. 通用文件调用 AttachmentStore.saveFile/saveFileStream；本地 provider 将原件写入 DSH_HOME/attachments/v1。file-objects 以内容摘要保存对象，files 下提供保留净化文件名的地址；日志中的 FileAttachmentRef 是引用与元数据，没有内嵌完整二进制。[B][E]
3. 暂存回执按接收 Agent 的确切 Session 对象管理，解析时区分未知或其他会话回执；bindPrompt 将回执关联到请求，队列或历史观察后回收已接受回执。回执退役与永久原件删除不是同一操作；attachment 文档明确暂缓引用感知的垃圾回收。[A][G]
4. LLM 层通过附件 provider 的 fileHostPath 和文件系统 provider 的 processPathFromHostPath 映射可读路径。宿主路径存在不等于执行环境必然可读；映射失败只给不可访问提示，不能保证后续模型一定能打开文件。[D]

这些证据足以证明通用上传原件的存在；不构成对鉴权全链路、跨账号隔离或生产可靠性的独立运行验收。

## 4. 首次、工具往返和后续 turn

### 4.1 通用文件

设用户提交正文和 a.pdf：存储层保留原 PDF 字节；持久消息携带 file 引用；第一次模型请求中该块变成名称、大小与路径提示。**没有在这条投影代码中进行 PDF 转文本、预览提取或全文注入。** 文件名以 .pdf 结尾本身不会改变 projectFilesToText 的行为。[B][C][D][E]

模型若需要正文，须选择当前执行环境确实可用的工具。内置 read 是按行读取 UTF-8 文本；工具包明确把 PDF、音频和视频列为尚未实现，图片使用独立 read_image。因此，通用存储可以接收 PDF 字节，不代表内置 read 能理解 PDF 页面、公式、图表或扫描内容。[H][N]

工具读取结果落入会话后，Loop 的下一 step 再派生当前历史；用户后续消息同理。因此准确区分如下：

| 判断 | 核实结论 |
| --- | --- |
| 首轮能知道用户给了哪些通用文件 | 可以，靠原消息中的文件引用投影；路径可用性另行判断。[C][D] |
| 首轮自动得到 PDF 正文、短预览或页图 | 在所读通用文件路径中不能证明；已有相反证据是统一引用投影及内置 PDF 支持仍待实现。[C][D][H] |
| 模型可在首个 turn 内按需读 | Loop 支持模型→工具→模型多 step；但实际文件类型处理能力取决于所装工具，不保证 PDF 可读。[F][H] |
| 第二轮起附件提示不再进入请求 | 不成立为统一规则。它作为当前历史的一部分，直到被 surface 操作改变。[C][F] |
| 已读全文只发送一次，后面永不再携带 | 不能证明；普通工具结果进入历史后仍会被派生，裁剪或压缩才可能改变它。[F][M] |
| 服务端只上传一次，所以后续模型不再消耗附件上下文 | 不能这样推断。原件上传、供应商图片传输复用、请求历史和上下文计费是不同层次。[C][D][L] |
| 压缩后必然自动重建完整附件清单并补回路径 | 未见这样的通用保证；摘要指令只要求保留继续任务所需的重要引用，不是有校验的附件目录重建契约。[K] |

### 4.2 图片与 Files API

ImageBlock 与 FileBlock 分开定义。DeepSeek adapter 的 serialize 将已准备图片转成图像内容，可用 base64 或 Files API 的 file_id，并附图像提示；这是图片请求序列化，不是原生 PDF 支持证明。[B][L]

inputModalities 不含 image 时，LLM 层将图片替换成文本省略提示。图片能力可用也不意味着每次无限发送：image-offload 仅在特定预算失败的恢复路径中选择旧图片出现位置，追加 image/offload 决策，之后这些位置持续以文本替代，换路由或预算增大不会自动还原；通过新工具读取可生成新的图片出现位置。[D][M][N]

所以图片可有“先作为图片输入，超预算后仅保留提示、需要时重读”的行为，但触发条件是路由能力和预算恢复，**不是固定首轮/第二轮边界**。[D][M]

## 5. 通用 Loop 与 context compaction

### 5.1 Loop 的可复用部分

core 文档把会话日志、系统提示组装、工具注册、Agent 契约及具体 agent-loop 分开。Agent 契约允许替换 Loop；默认实现的关键路径为：认领 inbox → pre-step → 记录输入与请求状态 → deriveMessages → LLM 流 → 保存助手消息 → 执行工具 → 进入下一 step。没有工具与新 steering 时结束 turn；工具执行可把 additionalContexts 加入下一 step。[F]

agent-loop/src/agent.ts 的 buildRequest 从 session.deriveMessages() 获取当前完整边界历史，并冻结请求；不是仅把“本轮新消息”发给模型。文件与图片的适配在 LLM 请求边界进行，而不是把 PDF 处理硬编码进通用 Loop。[C][D][F]

### 5.2 压缩改变当前 surface，保留原始日志

compaction 是可选能力，不是 Loop 核心强制算法。compaction-basic 通过 pre-step 压力判断与 request-error 的上下文溢出恢复进入压缩；可选工具结果 pruner 先把超长文本结果缩成头尾，可能无需再调用摘要模型。[K][M]

摘要事件本身是 log-only；真正进入模型的是新的 user/message checkpoint，用 surfaceOp.replace 替换旧 surface 区段，sourceEventSeqs 记录来源。原事件没有被从 append-only 日志抹去；下一次 deriveMessages 使用替换后的 surface，不会自动把所有 shadowed 原文重新塞回请求。[K][J]

摘要指令要求保留关键事实与引用，但不保证逐个保留附件引用、页码或原文。原件仍在附件存储、原事件仍可精确查询、模型当前还能看到完整路径，是三个不同命题。不能以“日志可恢复”替代“模型已自动重获附件”。[A][C][K]

## 6. session-query 的准确语义

| 接口/概念 | 源码与官方契约 |
| --- | --- |
| 逻辑会话语料 | 对同一 session 优先使用 live 来源；persisted 来源补足冷会话。它不是把内存与持久日志简单重复拼接。[I][J] |
| readSession | 返回同一观察下完整、克隆且经过重放校验的原始日志及会话头；不等于模型当下的输入。[I][J] |
| readSurface | 返回同一观察下当前模型 surface 及 capturedThroughSeq 等信息；它反映已应用替换的上下文。[I][J] |
| readEvent | 按 sessionId、原始 seq 和可选前后事件数量精确读目标及有界邻域，可用于查原始事件；不是按 PDF 页或附件分段读取。[I][J] |
| current/shadowed/log-only | 分别表示当前模型上下文、被替换的上下文、只属于日志的事件。必须区分 event 尚存与其仍在 prompt 中。[I] |
| traceEvent | 区分位置替换关系与来源引用关系，可追踪旧事件被什么替换、哪些新事件引用它；追溯关系不自动恢复旧上下文。[I][J] |
| filterEvents 的 text | 对提取出的语义文本作大小写不敏感、空白可变的字面文本匹配；不依赖全文后端。[I] |
| searchSessions/searchEvents | 可选后端负责全文索引、排序与游标；SQLite provider 管理具体索引。searchSessions 按会话分组，searchEvents 在一个会话内检索。[I] |
| 搜索内容 | extraction.ts 从正文、工具调用/结果、todo 和部分失败状态提取文本；reasoning 不进入，file/image 块落到默认空结果，不读其原件。[J] |

因此，“可读 shadowed 日志”是准确的；“session-query 是可直接对附件正文做召回的文件 RAG”没有依据；“模型自动获得全部 session-query 方法”也不能从一个 ctx 服务接口推出。当前代码存在 tool-session-list 消费者，不应把服务层全部方法等同于模型已经注册的工具。[I][J]

## 7. 不能证实与迁移边界

- 未运行上传→模型调用→跨 turn→压缩→重读的端到端流程，不能声称线上体验、模型服从率、文件正确理解率或 token 节省效果已验收。
- 未证实 PDF/DOCX/扫描文档自动解析、公式和页图保留、首轮全文/预算预览、按页读取、文档级内容搜索；在内置 fs 工具范围，PDF 支持明确仍待实现。[H]
- 未证实所有第三方或实验插件都不可能处理 PDF；本文结论限定所列官方 attachment、LLM、Loop、session-query、compaction 与内置文件工具链。
- 未证实压缩能完整保存每个附件的目录与读取定位；摘要内容仍受摘要模型影响，不能把原始日志保存等同于摘要无损。[K]
- 未证实附件持续保存就意味着任意执行环境都可访问；路径必须经过 provider 映射，缺失时源码会明确输出不可读取提示。[D]
- 未证实前一对话看到的未标 SHA 文档对应哪个历史版本。若要判断其当时是否仅文本补充，需要当时的提交或快照；不能把本次版本结论反推整个项目历史。
- 对 MathCraft 的“首轮清单＋预算内正文预览、后续查询附件片段、压缩后重新发布目录”等要求，本文只能提供部分借鉴依据；这些不是已被本次调查证明的 DeepSeek 通用保证，也不代表 MathCraft 已实现。

## 8. 官方来源与源码定位

以下均为官方仓库、官方 API 或官方站点；源码链接固定到本次 SHA。链接标签包含实际源码路径，便于设计文档直接引用。行号用于定位入口，不代表证据只限单行。

- [A] [docs/subsystems/attachment.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/docs/subsystems/attachment.md)：持久附件、上传服务分工、引用与保留策略。
- [B] [packages/attachment/attachment/src/types.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/attachment/attachment/src/types.ts#L41)：FileAttachmentRef、图片引用及接收后的 prompt 类型。
- [C] [packages/llm/llm/src/content.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/llm/llm/src/content.ts#L146)：fileHandleText、projectFilesToText、图片省略投影。
- [D] [packages/llm/llm/src/index.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/llm/llm/src/index.ts#L1039)：fileReadPath 与 adapterStream 的无条件文件文本投影、按 inputModalities 投影图片。
- [E] [packages/attachment/attachment-local/src/file-store.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/attachment/attachment-local/src/file-store.ts#L79)：原字节保存、内容寻址、净化文件名和验证读取。
- [F] [docs/subsystems/core.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/docs/subsystems/core.md)；[packages/core/agent-loop/src/agent.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/core/agent-loop/src/agent.ts#L315)：turn/step 循环、工具继续与约第 710 行 deriveMessages。
- [G] [packages/client/file-upload/src/index.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/client/file-upload/src/index.ts#L106)；[src/http-route.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/client/file-upload/src/http-route.ts#L17)；[src/protocol.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/client/file-upload/src/protocol.ts)：通用文件/图片分流、暂存回执与协议路径。
- [H] [packages/fs/tool-fs/README.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/fs/tool-fs/README.md#L317)；[src/read.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/fs/tool-fs/src/read.ts#L72)：read 的 UTF-8 边界和 PDF 等待实现说明。
- [I] [docs/subsystems/session-query.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/docs/subsystems/session-query.md)：逻辑会话语料、surface 分类、精确读取、检索、追溯及错误边界。
- [J] [packages/session-query/session-query/src/index.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/session-query/session-query/src/index.ts#L203)；[src/extraction.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/session-query/session-query/src/extraction.ts#L15)：readSession/readSurface/readEvent 和语义文本提取。
- [K] [docs/subsystems/compaction.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/docs/subsystems/compaction.md)；[compaction-basic/src/index.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/compaction/compaction-basic/src/index.ts#L191)；[src/region.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/compaction/compaction-basic/src/region.ts#L476)；[src/summarizer.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/compaction/compaction-basic/src/summarizer.ts#L34)：触发、摘要指令和 checkpoint 替换。
- [L] [packages/llm/llm/src/types.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/llm/llm/src/types.ts#L80)；[packages/llm/llm-deepseek/src/serialize.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/llm/llm-deepseek/src/serialize.ts#L78)：ImageBlock/FileBlock 的区别、base64 与 file_id 图片传输。
- [M] [packages/compaction/compaction-image-offload/README.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/compaction/compaction-image-offload/README.md)；[compaction-tool-result-pruner/README.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/compaction/compaction-tool-result-pruner/README.md)：持续图片省略、工具输出裁剪与完整日志保留。
- [N] [packages/fs/tool-fs/src/read-image.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/fs/tool-fs/src/read-image.ts#L282)：read_image 注册、格式检查与图片结果。
- [O] [GitHub 仓库 API](https://api.github.com/repos/deepseek-ai/deepseek-harness)。
- [P] [固定提交及日期](https://github.com/deepseek-ai/deepseek-harness/commit/da0d9842537f4ce472691d53ad9467eaa5a0b0a8)。
- [Q] [根 package.json](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/package.json#L3)。
- [R] [官方预发布 dsh-v0.2.3-alpha.4](https://github.com/deepseek-ai/deepseek-harness/releases/tag/dsh-v0.2.3-alpha.4)；[发布列表 API](https://api.github.com/repos/deepseek-ai/deepseek-harness/releases?per_page=5)。
- [S] [发布 tag 指向 API](https://api.github.com/repos/deepseek-ai/deepseek-harness/git/ref/tags/dsh-v0.2.3-alpha.4)。
- [T] [官方英文子系统目录](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/)。
- [U] [官方 core 网页](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/core)。
- [V] [官方 session-query 网页](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/session-query)。
- [W] [官方 compaction 网页](https://deepseek-harness.github.io/deepseek-harness/en/reference/subsystems/compaction)。
- [X] [packages/context/file-reference/README.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/context/file-reference/README.md)；[src/index.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/context/file-reference/src/index.ts)：路径发现与无正文附加的边界。
- [Y] [packages/mcp/mcp-resources/src/tools.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/mcp/mcp-resources/src/tools.ts#L35)；[src/render.ts](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/mcp/mcp-resources/src/render.ts#L16)：URI 读取与二进制占位投影。
- [Z] [packages/context/session-reference/README.md](https://github.com/deepseek-ai/deepseek-harness/blob/da0d9842537f4ce472691d53ad9467eaa5a0b0a8/packages/context/session-reference/README.md)：文本快照、预算预览、spill 与非实时引用。
