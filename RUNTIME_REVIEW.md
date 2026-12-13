# Python XBot 运行时与产品审查

> 历史资料。本文保留当时的方案、测量或审查结论。当前行为见[使用手册](XBotv2/docs/README.md)，待办与验收范围见[路线图](TODO.md)。

审查了 dev-prod 上的 9386a17374bfee619bc63493dcaef3f2a9ab6068，以及同一工作树内的 XCore。覆盖 CLI、本地及远程 HTTP TUI、会话与线程、模型、工具、MCP、相关插件边界，以及 ACP 的部分实现。实测使用本地 mock、临时数据根和真实 tmux 终端。第 1 至 6 节记录实施前的基线与问题。第 7 节记录本轮实施和复验。

## 结论与优先级

| 优先级 | 发现 | 影响与修复方向 |
| --- | --- | --- |
| P1 | TUI 第一次连接失败后没有自动恢复流程 | 服务稍后恢复，窗口仍停在 Disconnected。让首次连接和断线复用同一个可取消的恢复流程，保留当前会话、输入和订阅位置。 |
| P1 | 模型无输出阶段的默认重试等待可达约 9 小时 | 16 次指数等待的基数为 0.5 秒，单次最长退避约 4.55 小时。设置总预算和单次上限，显示正在重试及何时结束。 |
| P1 | 日志同时存在噪声、归属错位和未排空的 stderr 管道 | 本地 TUI 父子进程可能争用同一轮转目标。高频日志掩盖启动阻塞点，子进程 stderr 反复输出还可能填满管道。归属、写入和关键阶段可观测性应一起修。 |
| P1 | 启动冷路径加载闲置 provider 和 MCP | mock 场景进程挂载约 2.32 秒，模型目录回调占约 1.22 秒。先在 provider 和载体入口按需加载，构建单一运行时配置快照，再调整 XCore 的扫描路径。 |
| P1 | 交互超时的边界和传递不一致 | MCP 初始化阻塞整个会话打开，HTTP 等待接受负值并转成无限等待，ACP 丢弃交互期限。分清执行期限、等待期限、恢复预算和清理期限。 |
| P2 | 归档分页依然重复解码整条消息，ACP 恢复累积所有页 | 实测相同 4 KiB 页的读取延迟随原消息体积明显上升。保留 JSONL，先收敛小字段投影和大正文读取路径，ACP 按正序分页输出。 |
| P2 | Config 跨域管理 Skills，若干传输依赖提前进入运行时 | Skills 安装与文档引用应由 Skills 自己负责。HTTP 依赖移到 HTTP 注入点。当前静态检查另有五个同插件 API 向实现的引用，按用途梳理。 |
| P2 | 设置全页布局与回归用例冲突，窄终端裁掉操作提示，会话搜索只覆盖当前页 | 先统一设置布局约定，让状态栏编辑和只读路径可完整操作，再让会话搜索查到持久化历史。 |

P1 表示会阻断交互、造成明显长等，或属于当前产品每次启动都支付的主要成本。P2 表示扩大历史、并发或遇到受限终端时更显著的质量和维护问题。表内缺陷的验证方式详见各节。

## 1. 启动顺序、耗时和 XCore

### 现在的启动顺序

1. CLI 解析命令，准备日志与路径，按命令绑定 workspace。serve 打开 HTTP 服务所用的运行时，再绑定 listener。once、session list、export 和 import 也打开完整的默认运行时，其中 once 没有启动 listener。session list 跳过了日志文件设置，但仍挂载运行时。[命令分发](XBotv2/main.py#L214) · [服务入口](XBotv2/main.py#L292) · [会话命令](XBotv2/main.py#L615)
2. 本地 TUI 先启动或复用服务进程，经 Unix socket 等健康检查，然后挂载 client profile，进入 Textual。远程 TUI 直接挂载 client profile。界面挂载后连接服务、打开会话、取得显示历史和线程状态，再启用日常订阅和监测。服务健康与当前会话可输入是两个阶段。[本地入口](XBotv2/main.py#L326) · [健康等待](XBotv2/main.py#L548) · [TUI 挂载](XBotv2/tui/impl/app.py#L293) · [会话接入](XBotv2/tui/impl/transport.py#L350)
3. 运行时解析 preset 与运行路径，创建 XCore 根上下文，Loader 导入插件入口并挂载进程服务。打开会话时再合并 workspace 与线程覆盖，获取现有 lease 或挂载线程。现有所有者沿持久化状态恢复各自内容，随后发布线程打开，恢复待处理输入，记录 session.opened。[Runtime](XBotv2/runtime.py#L26) · [配置树](XBotv2/loader/api/tree.py#L44) · [Loader](XBotv2/loader/impl/runtime.py#L125) · [会话打开](XBotv2/session/impl/manager.py#L598)

### 实测

| 阶段 | 样本与结果 |
| --- | --- |
| 新进程、新数据根，once 完成一个 mock turn 并退出 | 5 次，中位 3.748 秒，范围 3.703–4.935 秒 |
| 新进程、复用数据根、新会话，同一 once 场景 | 5 次，中位 3.684 秒 |
| 本地 TUI 从启动到 composer 可用 | 3 次，中位 4.316 秒，范围 4.246–4.387 秒 |
| 分阶段计时，同机新进程、server profile | 3 次，进程挂载 2.320 秒，打开线程 254 毫秒，提交到首个 MODEL_REQUEST_READY 76 毫秒，关闭约 27 毫秒，均为中位数 |
| 同法换 agent profile | 3 次，进程挂载 2.182 秒，打开线程 260 毫秒，提交到模型请求事件 64 毫秒 |

另一次独立计时得到启动前 Python 导入约 267 毫秒，进程挂载 2.337 秒，线程挂载 251 毫秒。打开新线程、提交首个模型请求分别计时，模型响应使用本地 mock。下文的回调、导入和解析都可能嵌套在挂载中，耗时不可叠加。没有跨平台启动数据，也没有网络 provider 的首 token 测量。

### 主要成本与实施顺序

- 模型目录挂载中位约 1.22 秒。只配置使用 mock 的运行仍同时导入 OpenAI、Anthropic 和 mock 实现。保留模型和 provider 的稳定目录契约，在选定可用 provider 时再载入 SDK，按 provider 缓存工厂。模型配置可继续校验类型和标量，真正调用前可以定位缺失依赖或 provider 初始化失败。回归要覆盖列表、设置、按模型切换、OpenAI、Anthropic、Responses、mock，以及多模态基线。[模型目录](XBotv2/llm/impl/plugin.py#L38)
- MCP 在无 server 时仍导入客户端依赖，插件导入约 288 毫秒。Config 导入约 261 毫秒，其中有 HTTP 载体依赖。YAML 树解析的累计中位约 214 毫秒。把 MCP SDK、FastAPI 路由与适配器放进相应启用路径。进程内复用已解析的内置 preset 与基础配置，workspace 和线程覆盖仍由现有解析入口合并，配置修改时显式刷新读视图。实测同一代码的 agent profile 只省约 138 毫秒，单独切 profile 的收益小于 provider 懒加载，值得继续消除离线命令对载体的启动依赖。[MCP 导入](XBotv2/mcp_plugin/impl/mcp_client.py#L18) · [配置插件](XBotv2/config/impl/plugin.py#L20) · [树解析](XBotv2/loader/api/tree.py#L132)
- XCore 已经有服务依赖索引和 settle 调度。当前 Context 构建 ready 集合仍读取根共享 registry 的全部 fiber，再过滤当前 scope 的可见对象。探针保留已有线程，打开第 1、6、21 个线程时，每轮首次全表候选为 41、256、901 条。三个样本的线程打开时间约 250、231、259 毫秒，这组数据证明扫描范围扩张，时间差仍小。保留同一 Registry 的所有权，以当前上下文和祖先的可见候选推进 fixpoint，按服务变化触发相关候选。回归要覆盖父子遮蔽、同轮依赖、ready 回调、启动失败回滚及关闭顺序。[XCore ready](XCore/xcore/context.py#L653) · [依赖调度](XCore/xcore/plugin.py#L509)
- TUI 应能先显示可用界面，再呈现进程启动、连接、打开历史等阶段，并正确锁定仍不可用的动作。每段只保留一次有意义的状态变化。把首屏、服务健康、会话可输入、历史首屏、首次模型请求分别计时，才能区分实际省时和等待呈现改善。暂时保留 workspace 恢复和缓存一致性路径，避免为提速重挂载或重复推断 session 身份。

## 2. 日志写入和可观测性

一个本地 mock once 产生 263 行、38,753 字节。139 行是插件状态，工具注册和注销各 53 行，共占 93.2%。它同时创建了零字节 transport 日志。复用数据根连续运行五次还会写 1,315 行、193,760 字节。三次本地 TUI 启动及其中一次短对话的合并观测，写了 899 行应用日志、156 行 transport 日志，API 请求、API 响应与 HTTP client 信息各 33 行。

- 两个文件各按 5 MiB、保留 3 个旧文件轮转，单个写入者名义上每通道约 20 MiB。两条通道都在配置日志时创建，普通健康检查和轮询也以 INFO 写入。轮转限制了单文件组体积，仍会持续写盘。父 TUI 与服务子进程可继承同一文件路径，各自持有轮转 handler，存在竞争。样本没有触发多进程轮转丢失，需单独补压力验证。[日志处理器](XBotv2/log_output.py#L110) · [子进程参数](XBotv2/main.py#L517) · [HTTP 访问日志](XBotv2/server/impl/http.py#L81)
- XCore 将单 fiber 状态以 INFO 落盘，注册和注销每把工具也各记一条。许多名字只显示 mount_process，对排障帮助有限。MCP 和子代理部分日志使用 Python 模块原名，未统一经过 xbotv2 的受管分类和结构化脱敏。服务子进程的 stderr 被设为 PIPE，正常运行时没有持续读取，退出分支才采集。反复写入可能堵塞子进程，本轮未触发管道满。[状态日志](XCore/xcore/plugin.py#L644) · [工具日志](XBotv2/agentloop/impl/tool_service.py#L161) · [MCP 日志](XBotv2/mcp_plugin/impl/plugin.py#L162) · [stderr 管道](XBotv2/main.py#L487)
- session.opened 已有耗时，失败日志主要给异常类型。服务进程就绪等待还缺阶段和失败原因。沿现有 RuntimeLog 与 XCore 事件补数据根与配置读就绪、运行时挂载、listener 已绑定、线程恢复和客户端接入或断开。记录角色、阶段、耗时、稳定原因码与必要关联 ID。用户可操作的 warning/error 用现有消息事件传给 TUI，底层 debug 留在诊断出口。日志不保存提示词正文、凭据或工具原文。[会话生命周期](XBotv2/session/impl/manager.py#L694) · [RuntimeLog](XBotv2/core/api/runtime_logging.py#L121)
- 默认 INFO 留给启动里程碑、绑定和有意义的状态转换。单工具和 fiber、健康轮询和常规 HTTP 请求移 DEBUG。已降级但还能用的能力发 WARNING，启动或执行失败发 ERROR。管理好父子进程的文件归属和清理策略，排空 stderr，运行到真正启用载体时再开 transport 输出。禁用级别应在格式化和脱敏前短路。JSONL rollout 继续承担持久化运行事件，诊断输出可以关闭、降级或轮转。

## 3. 超时和取消语义

| 路径 | 当前语义 | 判断 |
| --- | --- | --- |
| 本地服务启动 | 健康等待 15 秒，按墙钟计时，每次 HTTP 探测可等 1 秒。父进程关闭时发 TERM，5 秒后强制终止。 | 使用单调时钟和剩余预算。启动超时应报失败阶段。5 秒应与服务端停止接单、清理任务、落盘的行为对齐，强制终止要能在下次恢复中识别。[启动及关闭](XBotv2/main.py#L506) · [服务关闭](XBotv2/server/impl/listener.py#L15) |
| HTTP 请求与事件流 | 普通 HTTP 客户端默认 30 秒，事件流读等待无上限。流中有业务更新才产出数据。线程打开由共享创建任务负责，单一等待者离开时使用 shield 保持创建一致性。 | 空闲流可以长期存在。连接活性应有 transport 心跳和可取消的重连，恢复时按位置续订。共享挂载要继续去重，同时给客户端明确的接入与打开状态。[客户端](XBotv2/client.py#L85) · [流](XBotv2/session/impl/protocol.py#L135) · [共享创建](XBotv2/session/impl/manager.py#L571) |
| MCP 连接和列工具 | 会话初始化逐台串行，默认单请求约 30 秒，初始化与列工具各有自己的等待。两个无响应的本地可选 server 各设 350 毫秒，会话打开实测 1,008 毫秒，两个无 MCP 对照分别是 286、272 毫秒。 | 可选 MCP 的失败已允许降级，但当前等待仍阻断整个会话打开。给启用能力连接、初始化和工具发现共享预算，必需能力失败由所有者回滚，选配能力降级对用户可见。限制并发并保留注册和权限生效顺序。[MCP 挂载](XBotv2/mcp_plugin/impl/plugin.py#L126) · [客户端](XBotv2/mcp_plugin/impl/mcp_client.py#L70) |
| 模型调用和重试 | provider 默认请求超时 60 秒，相关 adapter 关闭 SDK 重试，XBot 在尚未向上游交付输出时重试。默认 16 次退避的累计时间为 32,767.5 秒，另加每次请求的时间。持续产生数据的流没有统一总截止时间。 | 保留流输出后不重放的原则。分别约束连接、首个有效输出、流读空闲和重试总预算，退避要有上限及抖动。UI 显示重试是一次可取消的等待。对 NaN、无穷退避参数等也应做显式校验。[重试配置](XBotv2/llm/impl/client.py#L15) · [退避循环](XBotv2/llm/impl/base.py#L111) |
| 前台工具、shell 和同步 IO | 通用工具执行计时从守卫和用户审批之后开始，执行后处理和持久化另算。shell 使用自身 120 秒默认上限。同步 handler 及已开始的写 IO 取消后可能等实际工作结束。 | 人的思考时间与工具执行时间分开合理。界面应区别执行超时、已请求停止和正在清理，用可控终止点保住输出及落盘一致性。[工具执行](XBotv2/agentloop/impl/tool_runtime.py#L146) · [shell](XBotv2/coretools/impl/shell.py#L30) · [文件写入](XBotv2/core/api/file_io.py#L142) |
| 等后台任务、子代理、HTTP 输入 | wait_shell 省略值无限等，0 为立即检查，负值同样早退。wait_subagent 显式拒绝负值，0 立即检查。HTTP input wait 校验有限数，零和所有负值进入无限等待。后台 shell 的执行期限另算，0 可明确表示不限。子代理的执行期限到达时中断实际工作。 | 等待的返回和实际任务取消要区分。共同的 wait 契约应让省略值、0、非法参数、正值明确，保留用户显式选用的后台长任务模式。子代理到期状态要能区分用户取消或预算到期。[后台 wait](XBotv2/jobs/impl/shell.py#L231) · [子代理 wait](XBotv2/subagents/impl/service.py#L435) · [HTTP wait](XBotv2/agentloop/impl/client_http.py#L368) |
| 交互审批与问答 | 交互问答允许传超时，审批可等待人决定。ACP 的交互回调直接丢弃 timeout_seconds，支持 form elicitation 的客户端也走这个入口。 | 默认人工审批无短期限合理。显式期限要贯通到启用该能力的传输，关闭窗口、用户拒绝及超时应能区分，pending 仍归交互所有者，TUI 是可操作的展示面。[问答与审批配置](XBotv2/interactions/impl/plugin.py#L89) · [ACP 回调](XBotv2/acp_plugin/impl/xbot_agent.py#L731) |

本轮直接测了 MCP 串行超时。模型默认退避时长按代码计算，HTTP 负值和 ACP 参数丢失由实现确认。没有为了验证上限等待九小时。针对 provider、工具 dispatch、shell、子代理、日志及 XCore 生命周期的回归共 87 项通过。现有通过项覆盖了已承诺的行为，仍缺本表中跨层契约的回归。

## 4. 插件边界、持久化与缓存

1. **Skills 存在实质的所有权穿透。** Config 每次启动负责复制特定 Skills 内容到数据根。复用同一数据根后，20 个文件的 mtime 均被改写。包内手册有指向仓库 docs 的相对链接，复制到运行时路径后，实际相对目标缺失。让 Skills 通过包资源读内置内容，或由 Skills 一次性发布带版本的完整文件组。Config 负责自己的覆盖文件。[复制源码](XBotv2/config/impl/seed.py#L20) · [内置手册](XBotv2/.agents/skills/xbot-plugin-development/SKILL.md)
2. **HTTP 注入已经有清楚的入口，顶层导入没有遵循它。** Config 等所有者通过 XCore 的 server 依赖注入注册载体，这个入口适合保留。FastAPI 及路由实现当前仍会随部分业务插件提前导入。将适配器导入移进各所有者的载体挂载回调，业务数据、生命周期、事件和各自的 prompt contribution 继续由所有者管理。通用架构检查通过。额外 AST 复查找到五个同所有者 API 到实现的引用，分别是 Core 文件系统、Persistence 存储和日志、Session 存储、TUI 服务。部分是工厂，值得逐项确认公共契约是否暴露实现类型，不能把这五处当成跨插件业务耦合。[Config 注入](XBotv2/config/impl/plugin.py#L15) · [架构检查](scripts/check_architecture.py)
3. **归档接口分页，正文解码成本仍按原条目付费。** 以 mock 生成三份独立历史条目，各做 24 次 4 KiB 正文页读取。原文 8 KiB、512 KiB、2 MiB 时，中位约为 2.7、4.8、18.5 毫秒，复测分别约 2.8、4.8、16.4 毫秒。预览查询也会解码消息行。ACP 恢复先攒齐所有页才正序发给客户端，常驻内存和出首屏前工作量随历史总量增长。保留 append-only JSONL 与现有元信息职责，从显示字段的轻量投影入手。大字段用有测量依据的分段或位置读取，普通短消息不需要额外索引复杂度。ACP 改用有界正序游标。块分页由 AgentLoop 归档所有者处理，通用存储不为具体插件长出字段。[历史查询](XBotv2/agentloop/impl/history_store.py#L687) · [正文页](XBotv2/agentloop/impl/archive.py#L159) · [ACP 恢复](XBotv2/acp_plugin/impl/xbot_agent.py#L713)
4. **渐进式发现有效，长会话中工具 schema 会积累。** 每次查找有限量，已揭示的 schema 在活跃线程后续请求继续加入，主要在可用工具身份变化或关闭发现时清理。保留工具调用结果和正常注入的历史，避免每轮主动删改，维持缓存前缀。先统计首次工具 schema 数量、达到若干阶段后的已揭示工具数、真实 provider 缓存读入、compact 前后 token 和大历史 RSS。若累积确实压缩有效空间，把工具分组调整与任务阶段或 compact 对齐，保持顺序确定，校验权限撤回即时生效。本轮使用 mock，未得到真实 provider 缓存命中或 RSS 长跑结论。[工具呈现](XBotv2/agentloop/impl/tool_presentation.py#L31)
5. **文档的工具召回说明已与实际命令漂移。** TUI、Goal、Subagents 文档仍提到 recover_tools 或 /recover-tools，当前模型可发现的是 archive_records，/recover 面向中断输入。内置手册发布路径和例子应一起校对，示例由真正注册的工具与命令做轻量检查。[TUI 文档](XBotv2/tui/doc/design.md#L111) · [Goal 文档](XBotv2/goal/doc/design.md#L35) · [子代理文档](XBotv2/subagents/doc/design.md#L35)

## 5. TUI、设置和人机交互

- **启动接入与恢复。** 用真实终端连接尚未启动的服务，确认界面第一次收到连接失败。随后同地址启动服务，健康接口返回 200，6 秒后原窗口仍显示 Disconnected。启动回调失败直接返回，reader 与 watchdog 未建立。已接入之后有读流恢复路径，两处应复用同一套连接生命周期。短暂网络故障自动恢复，配置无效的提示应让用户先编辑，避免无效重试。恢复须保留草稿、已选会话和未决审批，避免重复连接或提交。[TUI app](XBotv2/tui/impl/app.py#L293) · [传输](XBotv2/tui/impl/transport.py#L350)
- **当前 CLI 已经复用服务切换会话。** 实际入口只设置 LocalSessionNavigation.reload，普通会话选择走同一服务。带 request 回调的重启分支是嵌入可选能力。显式 /reload 用于重载进程级配置，继续保留。[CLI 入口](XBotv2/main.py) · [会话切换](XBotv2/tui/impl/app.py)
- **狭窄窗口有明确的操作损失。** 在 80×24 实走了短回合、/session、/settings、只读 Runtime variables、/statusline 和 /status。调整到 46×18 后，状态栏设置仍显示列表和预览，但操作提示被裁掉。只读变量里的长路径只看得到一部分，横向查看的发现性弱。/status 的操作区仍可保留，主体可滚动。用统一的置底操作区和滚动正文处理紧凑尺寸，长路径可以按选中项查看完整值。保留固定高度的任务展开区和允许换行的状态栏，颜色沿现有终端语义。[状态栏设置](XBotv2/tui/impl/view/status_setup.py#L19) · [配置编辑布局](XBotv2/tui/impl/view/settings.py#L32)
- **会话搜索和翻页互相影响。** 走 HTTP catalog 时，查找只过滤当前页。下一页和上一页也作为普通选项加入，输入筛选可能把翻页入口一起隐藏。产品上需要显式的分页控件或由持久化目录在同一游标范围搜索。当前已提示有分页时只筛这一页，问题在搜索范围与操作恢复成本。静态确认代码路径。[会话选择](XBotv2/tui/impl/app.py#L852) · [选择器](XBotv2/tui/impl/view/pickers.py)
- **流畅度要按两类负载诊断。** 现有 transcript 有 viewport 和保留窗口，归档正文也按需求取，本轮保留这些边界。长回复在流中会对增长中的全文重复 Markdown 排版，归档分段跨代码块等结构还可能产生格式断裂。先测真实终端的大输出输入延迟、滚动帧时和切换历史的响应，用已有的合并节奏降低对完整缓冲的重复重排。本轮的 tmux 验证确认了面板和重连缺陷，未采集逐帧延迟。[消息渲染](XBotv2/tui/impl/view/entries.py#L244) · [transcript](XBotv2/tui/impl/view/transcript.py#L354)
- **设置布局与现有回归约定冲突。** TUI 全套 952 项通过、1 项失败。80×24 下打开设置，transcript 高度变为 0，直接违反当前用例要求保留对话区域的断言。单独重跑同样失败，主题样式明确隐藏了对话区、面板、队列、输入和状态栏。需要统一设置究竟是全页编辑还是标准尺寸下留一段对话，按共同的设计约定修实现和用例。草稿及正在等待的审批优先级仍应保留。[主题样式](XBotv2/tui/impl/theme.py#L88) · [回归用例](XBotv2/tui/tests/test_app.py#L2439)
- **状态页开得慢时缺就地反馈。** /status 等待重新请求线程数据，再查询本地 Git 分支。/statusline 也会等本地 Git 子进程，而它没有显式期限。可以先用已有状态绘制，再做异步补齐和取消。输入速率已有显示，但其分母包含首个输出前的网络、排队和预填充延迟，应标为用户侧有效速率。输出速率也应保留可用性说明，只有 provider 及运行时给出所需数据时显示。[状态命令](XBotv2/tui/impl/app.py#L989) · [速率核算](XBotv2/tui/impl/turn_metrics.py#L40)
- **完成任务会离开活动区。** 实际 reducer 收到终止事件时将该任务移出展开区，向对话增加一条带稳定 ID 的完成提示。首次加载的任务列表也只进入正在执行或等待中的任务。孤立渲染函数对完成项的排序当前不会触达生产活动区。Jobs 用 wake=False 将完成通知排到后续自然步骤，完成缓存继续受条数与字节预算约束。[活动区 reducer](XBotv2/tui/impl/state.py) · [完成事件](XBotv2/jobs/impl/plugin.py)

发布配置静态核对确认默认是 OpenCode Go 的 deepseek-v4.1-flash、high 强度、文本和图像输入。x-opencode-session 仍用运行时注入的 session_id。真实账号、联网模型兼容、首 token 和缓存命中率留给后续针对性的验证。[随包配置](XBotv2/xcore.yaml#L148)

## 6. 建议落地顺序与完成标准

1. **先让用户能恢复并知道在等什么。** 修首次连接状态机、provider/MCP 的等待预算、日志归属和关键阶段。验收用延后启动、连接后断线、多个慢 MCP、模拟可重试 provider 错误、带任务的关闭。连接恢复后继续原会话，仍能操作审批，等待可取消，日志能定位阶段、原因与耗时。
2. **再缩短所有用户的冷启动和切换。** 优先懒加载 provider 与 MCP，收敛配置解析和 process profile。普通本地会话切换复用已有同一服务的路径。用相同机器、新进程和样本回测，分别报首屏、服务健康、会话可输入、可见历史、首请求。随后用多 scope 样本评估 XCore 可见 fiber 索引，先验证生命周期顺序再比较增量成本。
3. **实测长会话和终端交互，验证之后再收敛布局及数据路径。** 先修有现场或回归证据的设置、状态栏、会话查找、后台任务排序。覆盖 80×24、46×18 和宽终端，验证键盘、鼠标、草稿、审批、滚动、退出。历史分段和 ACP 回放需分别验首条延迟、内存峰值、重复读取，以及关闭再打开后可用性。缓存实验使用同一模型和可控的长任务，逐步记录前缀变化、provider 返回的 cache read、实际上下文使用及 compact 前后差异。

## 验证记录

- 使用仓库 .venv 的 Python 3.13。启动与归档计时、终端快照、MCP 对照都基于本机和临时数据根，原始记录在忽略目录 .cache/runtime-audit。
- 架构检查通过，执行的是 scripts/check_architecture.py --scope all。超时、日志和生命周期回归 87 项通过。后台任务、提示词及工具缓存 35 项通过。TUI 全套 952 项通过、设置布局 1 项失败，单独重跑复现。
- 未执行真 provider 或远程 ACP 客户端验收、长跑 RSS、终端逐帧性能和多进程轮转压力。相应结论在上文均标明是静态审查、局部测量或待验证。没有启动 C++、Docker 或 HarnessBench。

## 7. 补查与实施后的启动依赖

下图来自实际 HTTP server profile 打开一个 mock 会话时的服务绑定。箭头表示被依赖服务先就绪。只画主干，HTTP 适配和选配插件沿现有入口接入。

```mermaid
flowchart TD
    Host["RuntimePaths、RuntimeLog、Loader"]
    P["Persistence"]
    S["Session 进程服务和 ReplayPool"]
    A["AgentLoop 进程归档"]
    L["LLM 模型目录"]
    C["Config 资源和线程 Settings"]
    H["Server listener 及 HTTP 贡献"]
    T["Session lease、线程路径和 repository"]
    B["AgentLoop artifacts、工作集、inbox"]
    M["LLM 线程模型与 Agents 选择"]
    E["Session 线程事件流"]
    R["AgentLoop engine"]
    Host --> P --> S --> A
    Host --> L
    Host --> C
    S --> T
    A --> B
    T --> B
    L --> M
    C --> M
    B --> M
    B --> E
    B --> R
    M --> R
    E --> R
    S --> H
    A --> H
    C --> H
```

- **根、会话、线程有不同的所有权。** Loader 解析角色后导入声明，注册根 facet。配置、存储、模型目录和服务管理在根上共享。Session 打开业务会话，取得 lease，建立归档对象，再建立线程。Session 提供线程路径和 repository，AgentLoop 恢复工作集、inbox 并建 artifacts。Agents 要等配置、模型、catalog 与恢复后的 state，才能发布初始化，Session 从 state 绑定事件流。AgentLoop engine 要等 Agents 选择、已恢复 inbox 和事件流。这里有跨所有者交互，实际的服务级依赖是单向的。没有按 YAML 声明顺序强行串联。[Session](XBotv2/session/impl/plugin.py) · [AgentLoop](XBotv2/agentloop/impl/plugin.py) · [Agents](XBotv2/agents/impl/plugin.py)
- **适配器与选配能力不属于核心依赖链。** Server 提供载体后，Config、Session、AgentLoop、Agents 和 LLM 沿各自的注入点贡献路由。注册 HTTP 路由的 module import 现在也移入该注入点。Session 的状态事件仍可使用，事件契约的导入不再加载 FastAPI。Config 线程 facet 删除了未消费的 Sessions 注入。Skills、MCP、Jobs 继续在各自已经声明的作用域使用核心服务。未启用 MCP 不构造 SDK 连接，选定 provider 才加载 SDK。CLI once、session list、import 和 export 使用已有 agent profile。[Loader](XBotv2/loader/impl/runtime.py) · [HTTP 契约](XBotv2/server/api/contracts.py) · [模型目录](XBotv2/llm/impl/plugin.py)
- **XCore 避免跨无关线程扫描。** 使用实际上下文树选出自己和后代的 fiber，保持既有 registry 顺序。服务发布和清理由 owner 索引直接取该 fiber 的绑定，依赖重新调度沿既有 label 与 service 索引。父子服务隔离、ready、失败回滚和按反向加载顺序关闭仍由 XCore 负责。对照探针中，第 1、6、21 个线程的单轮候选上界都为 38，原来的首次全表扫描候选为 41、256、901，原来扫描还会随本线程新增 fiber 继续增加。[作用域收敛](XCore/xcore/context.py) · [fiber 选择](XCore/xcore/plugin.py) · [绑定索引](XCore/xcore/service.py)
- **当前主要耗时已转移。** 这一批 server profile 的根挂载中位 829 毫秒，线程 158 毫秒。冷路径里 Session 导入约 198 毫秒，AgentLoop 导入 78 毫秒，Browser 导入 72 毫秒。导入与阶段计时有重叠。后续如果继续压缩 Browser 等线程专用入口的过程导入，应按实际热点调整入口自身，保持 Loader 只从现有声明发现 facet。局部的 provider 懒加载不需要为每个插件再维护一份 scope 配置表。

### 实测对照和实施边界

| 指标 | 基线 | 本轮复测 |
| --- | --- | --- |
| once 新进程、新数据根，中位数 | 3.75 秒 | 1.53 秒 |
| 本地 TUI 到 composer 可用，中位数 | 4.32 秒 | 两组各三次，中位数 2.84 和 2.90 秒 |
| server profile 根挂载、打开 mock 线程 | 2.32 秒、254 毫秒 | 829 毫秒、158 毫秒 |
| once 默认应用日志 | 263 行，38,753 字节 | 19 行，3,759 字节 |
| 服务迟启动和二次启动 | 服务迟启动后原窗口仍显示 Disconnected | 原窗口正常接入。完整重启后原会话保留历史，并完成下一回合 |
| 两个各 350 毫秒、均无响应的 MCP | 1,008 毫秒 | 788 毫秒，同轮无 MCP 对照约 180 毫秒 |

- 默认 INFO 保留配置、挂载、监听和会话等启动里程碑。轮询、本来成功的单次 HTTP 访问、工具注册和常规 fiber 状态降到 DEBUG。无载体的 CLI 禁用 transport handler，启用载体时延迟创建文件。父 TUI 和派生子服务使用两组固定日志名，父进程持续排空 stderr。默认轮转大小和保留份数沿用。多组同数据根同时启动的轮转仍待专门压测。
- TUI 首次连接只自动重试安全的 hello，确认服务可接入后才发会话创建请求。事件流有 15 秒 keepalive 和 30 秒传输读空闲上限，正常的空闲会话可以长期订阅。设置保留两行对话，窄屏的状态栏设置操作和变量横向查看有明确提示，状态面板先打开，再异步刷新。会话分页入口不会被搜索藏起来，过滤范围仍是当前页。
- 核心工具默认 60 秒，单工具正数配置优先。前台 shell 允许模型按次传入时限，默认上限 120 秒。后台 shell 的执行时限 0 表示不限。wait_shell 的 0 表示轮询，省略可一直等。job(action=wait) 用秒，0 表示不限。两者底层共用 JobsPort.wait。wait_shell 和 HTTP input wait 现在明确拒绝负数，各自原有的 0 行为保留。
- provider 从第一次可重试失败起最多再等 60 秒，单次退避最多 8 秒，已输出的流继续沿现有规则运行。已有显式无限重试选项保持有效。MCP 已启用连接限四路并发，共用单服务器原配置的启动期限，保持工具注册顺序。实测里会话打开仍包含 transport 清理时间，选配 MCP 还在会话初始化路径上。
- ACP 已改为按正序拉取历史页并立即输出，同时遵守交互期限。大正文分段读取还需要设计可安全接入的存储投影。当前通用存储会拒绝已注册 owner 模型的任何结构变化，直接加表会导致已有数据根打开失败。本轮保留现有记录和索引，未引入额外缓存、迁移或兼容分支。同样 4 KiB 的正文页在 2 MiB 样本上仍约 20 毫秒。

### 实施验收

TUI、日志、provider 与 Skills 联合回归 983 项通过。最后一次针对 TUI、模型、CLI、协议、ACP、MCP 及 XCore 的复验为 410 项通过。真实 stdio MCP、持久化、AgentLoop 和嵌入等集成用例 43 项通过。最后调整网络恢复后，传输和状态回归 138 项通过。这些测试批次有交集。

真实 tmux 检查覆盖窄屏状态栏预览、只读变量、服务迟启动以及原会话在服务重启后完成下一回合。空闲 SSE 上接收 SIGTERM 后，进程约 225 毫秒退出，写租约可重新取得。验收脚本已修正为当前 SessionScope 调用。

OpenAI 适配器模块导入检查确认未加载 Anthropic SDK。模型输出和超时回归使用本地 SDK 与回环测试端点。真 provider 缓存指标、长会话 RSS、逐帧渲染和多进程轮转尚未复测。

## 8. Python 全栈清理复审

复审基线为已推送到 dev-prod 的 7d5a4649。四路 Terra 分别检查运行时、存储、插件和客户端。以随包插件注册与实际消费者为入口核对，发现问题后回到可达路径复查，再针对已确认的变更做回归。

| 范围 | 复查路径 |
| --- | --- |
| 启动与核心运行时 | CLI profile、XCore 事件分派、Loader 生命周期、线程挂载和卸载、AgentLoop 输入与恢复、provider 装载、工具发现与提示注入、compact 事务 |
| 存储与任务 | JSONL 追加与 SQLite 投影、断点恢复、目录元信息、工作集和显示分页、原文 artifact、后台任务等待与取消 |
| 插件边界 | Coretools、Agents、Browser、Caption、Config、Content Cache、Goal、Interactions、MCP、Permissions、Sandbox、Skills、Subagents、Team、Todolist、Usage。重点确认子代理挂载声明、审批、插件自己的数据和提示 |
| 客户端与载体 | ACP 多轮对话和事件流、TUI 会话与历史恢复、HTTP/SSE 事件及配置版本、Web 设置编辑和保存。Web 其余视图与命令只有套件覆盖和局部静态复查 |

### 已修正

| 问题 | 变更与验收方式 |
| --- | --- |
| ACP 多轮输入共用请求 ID | 每次 prompt 生成独立 ID。事件转发任务已经结束时，提交前立即报告错误。本地完整运行时连续发送三轮，包含相同的后两轮，并检查历史、分叉和无订阅时拒绝提交。[实现](XBotv2/acp_plugin/impl/xbot_agent.py) · [回归](XBotv2/tests/acp/test_adapter.py) |
| 两个 Loader 使用同一目录，先退出的一方移除了共享导入路径 | 只对 Loader 自己加入的路径计数，最后一个持有者退出时移除。用两实例和真实临时模块验证延迟导入。[实现](XBotv2/loader/impl/runtime.py) · [回归](XBotv2/loader/tests/test_runtime_scopes.py) |
| 压缩成功后，监听器抛错导致事务报告失败 | 历史替换后先记录提交，再发出压缩与历史通知。一次事件派发失败会记录错误，后续事件类型继续派发。全量消息快照由两份收敛成一份。回归覆盖压缩后监听器抛错及后续历史变更事件。[实现](XBotv2/compact/impl/service.py) · [回归](XBotv2/tests/core/test_compact.py) |
| 历史显示页按元数据体积选行，实际正文可能远超预算 | 先读取记录位置和正文大小，按累积正文大小决定页边界，再解码入页记录。旧数据里的单条超限记录仍可读取。回归覆盖正反向游标和超限单条数据。[实现](XBotv2/agentloop/impl/history_store.py) · [回归](XBotv2/agentloop/tests/test_history_store.py) |
| TUI 事件出现断号或游标过期时可能越过缺口 | 先重建历史、未决交互和活动任务，再从新游标恢复。首次接入、切线程和自动恢复共用任务读取。连续失败有上限，应用到后续编号事件后重新获得恢复预算。回归覆盖连续失败、两次独立断线，以及断线期间结束的任务移出活动区。实走服务重启后原会话继续下一轮。[实现](XBotv2/tui/impl/transport.py) · [游标回归](XBotv2/tui/tests/test_transport.py) · [任务回归](XBotv2/tui/tests/test_controller.py) |
| TUI 重连后可能继续显示已经结束的压缩 | Compact 通过现有状态收集事件提供正在压缩的状态。TUI 重建基线及读线程状态时据此恢复，分别验证掉线期间完成与重连时仍在执行。[插件](XBotv2/compact/impl/service.py) · [状态归约](XBotv2/tui/impl/state.py) |
| 浏览器工作台的插件配置表单遮住保存错误 | 表单编辑全局、工作区或会话对单个插件的配置覆盖，例如 Compact 的自动压缩开关和阈值。文件保存请求失败后，表单显示失败原因并保留编辑内容。单测覆盖请求失败后重试。[实现](XBotv2/web/src/components/PluginConfigPanel.tsx) · [回归](XBotv2/web/src/components/PluginConfigPanel.test.tsx) |
| 会话插件配置已写盘，运行中的线程刷新失败 | 服务返回已经写入的版本，浏览器显示已保存到磁盘以及重试刷新入口。重试使用已写入版本，遇到更新的文件版本仍返回冲突。[写入](XBotv2/config/impl/session_overlay.py) · [表单](XBotv2/web/src/components/PluginConfigPanel.tsx) |
| 浏览器工作台切换插件、配置层或关闭对话框会丢草稿 | 草稿按实际配置层和插件保留在页面内存，保留编辑时读取的版本。切换另一插件、切换配置层、关闭后重新打开均可继续编辑。真实浏览器验证了 Compact 配置草稿跨层及重新打开。[对话框](XBotv2/web/src/components/SettingsDialog.tsx) · [浏览器回归](XBotv2/web/e2e/real-workbench.spec.ts) |
| 会话目录重复读取元信息，首次消息写入中断后也可能误标 Empty | 目录复用分页取得的标题、工作区和线程数，用一条索引查询识别本页已有已提交消息的会话。对计数缺失的未激活会话，才检查其日志是否有未入索引的尾部。故障回归验证直接调用目录能恢复漏掉的第一条消息，且线程保持未激活。[目录](XBotv2/session/impl/manager.py) · [归档](XBotv2/agentloop/impl/archive.py) |
| 压缩在两次写入之间中断后，工作集已替换却被记为中止 | 工作集替换与提交标记写入同一 JSONL 批次，共用一次 SQLite 事务。从日志写完、SQLite 提交前中断的注入点恢复后，压缩摘要和提交标记一并生效，原始对话历史仍可读取。[压缩](XBotv2/compact/impl/service.py) · [故障回归](XBotv2/agentloop/tests/test_history_store.py) |
| Caption 进入时重复判断子代理身份 | 由插件的挂载声明负责，删除服务内部的重复判断和状态。[实现](XBotv2/caption/impl/plugin.py) |
| 集成用例存在时序和契约漂移 | YAML 语法测试用位置固定的非法字符验证行列。HTTP 的短时提问用例从已知游标读取，避免并发提交走在订阅前而漏事件。队列编辑用例核对现有的人工输入类型字段。[配置回归](XBotv2/tests/core/test_server_plugin.py) · [HTTP 回归](XBotv2/tests/integration/test_http_transport.py) |

输入哈希和 Team 消息标识用于检索原文、幂等、冲突识别或去重。Permissions 负责审批，Sandbox 负责执行约束，两者分别生效。Goal 与 Todolist 各自拥有持久数据和提示注入，继续沿各自的插件边界运行。

### 剩余缺口

- **大正文读取仍有边界。** 大正文的分段读依然可能解码整条记录，显示工具结果时为补齐调用参数也可能读取额外正文。当前修到显示页的主正文预算，单条大对象和这些次级读仍需要独立数据验证。[归档读路径](XBotv2/agentloop/impl/archive.py) · [历史存储](XBotv2/agentloop/impl/history_store.py)
- **同事件投递边界。** 同一事件类型的较早监听者抛错仍能阻止该类型的后续监听者，关键监听者的投递约定仍需单独验证。[XCore 事件分派](XCore/xcore/events.py)
- **产品性能还有未实测项。** Anthropic 默认请求未显式提供缓存标记，实际 provider 命中率待验证。长会话 RSS、长 Markdown 的逐帧排版延迟和多进程日志轮转也缺本轮数据。扩展 Job runner 的取消异常、递归任务过滤目前只有静态发现，生产内置调用未命中这些边界。[Anthropic 适配](XBotv2/llm/impl/anthropic.py) · [任务注册表](XBotv2/jobs/impl/registry.py)

### 本轮验证

- TUI 全套 954 项通过。真实 tmux 接入延迟启动的服务，服务重启后保留同一会话的上轮回答并完成下一轮。
- ACP、Loader、归档、Compact、Caption 联合回归 86 项通过。启动与插件生命周期 55 项通过，服务器插件 10 项通过。架构边界检查通过。
- 独立复跑全部 HTTP 集成测试，115 项通过，覆盖真实本地 HTTP、审批和提问超时、队列、后台任务与 Goal 续跑。
- Web 49 个测试文件、258 项通过，TypeScript 编译检查通过。
- 压缩落盘、目录元信息及首次消息恢复的后续回归共 47 项通过。配置 HTTP 回归 5 项通过，覆盖 503 返回已保存版本、旧版本冲突和正确版本重试；浏览器工作台更新后 259 项和 TypeScript 检查通过。
- TUI 断线恢复、线程状态和 Compact 的联合回归 219 项通过。Web 后续 261 项与 TypeScript 检查通过，已有 Chromium 端到端用例实际切换配置层，关闭后重新打开并确认草稿。
- 真实 JSONL 和 SQLite 的合成分页探针使用每条 512 KiB 正文，独立启动读进程，每组读九次。历史由 20 增至 96、160 条时，首个显示页分别为 20、63、63 条，读取中位数约为 130、501、576 毫秒，读进程峰值 RSS 比开始读取前增加约 5.3、5.5、5.3 MiB。这一组验证了页面的正文预算；大正文密集页的延迟仍可感知。该样本只测显示分页，整会话长期运行和工具参数次级读取不在其范围内。
- 全量 Python 聚合运行超过时间预算。首次执行浏览器测试使用默认缓存，六项未能启动 Chromium。复查找到工作区已有 Playwright 缓存，复用其中与 Python Playwright 对应的 Chromium 后，Browser 插件与核心集成共 41 项全部通过。真实 provider 未验收。
- 浏览器工作台使用 Chromium 连接本机 Python 服务。四个端到端用例首次并行执行时，目录翻页通过，其他三项失败。截图显示不同测试拿到了同一串 MockLLM 的不同阶段回复，测试服务按相同模型复用有状态的模拟客户端。分别启动服务后，审批恢复、活动流重连均通过。工作台工具与图片用例的首个响应需要约 6 秒，其原有断言只等 5 秒；将这条断言与测试模型的延迟对齐后，独立运行通过。并行复验见第 9 节。[测试服务](XBotv2/web/e2e/real_server.py) · [工作台用例](XBotv2/web/e2e/real-workbench.spec.ts)

## 9. Python 与 XCore 代码清理复审

以已推送的 2f8d1290 为起点，四路 Terra 分别复查运行时、持久化、客户端和插件。清理针对实际调用中的重复操作和可缩减的实现。

- TUI 同一订阅复用一个切换监听任务，收到事件时只读取后续帧，订阅退出时统一收尾。回归覆盖空闲时切换、取消、断号和重复帧。[传输](XBotv2/tui/impl/transport.py)
- 会话页对活动线程只归组一次。管理器用相同的归组方法处理单会话查询、重命名、删除和线程列表。会话和线程分页共用游标编解码，线程页按有序归并去重，达到页大小即停止。[目录与线程分页](XBotv2/session/impl/manager.py)
- 线程先完成持久历史恢复，再构造并发布运行态，删掉初始化时的空历史和补写状态方法。Usage 每次写入只取一次快照，同一行同时用于计算增量及选择写入操作。[线程初始化](XBotv2/agentloop/impl/plugin.py) · [Usage 存储](XBotv2/usage/impl/storage.py)
- MCP 直接校验 SDK 已展开的工具列表，省去外层对象的包装和拆解。配置模块移除了只有测试调用的平行写入入口，产品写入由现有资源服务和 HTTP 路由负责。[MCP 客户端](XBotv2/mcp_plugin/impl/mcp_client.py) · [插件配置](XBotv2/config/impl/plugin_catalog.py)
- XCore 用同一套注册实现 on 和 once，并在调用前领取一次性监听器。off 能按原回调注销，前序监听器提前停止时后续一次性监听器还能用于下一次派发。waterfall 支持同步终点。匹配通配事件时每个作用域只拆一次事件名，默认日志级别跳过 DEBUG 的计时和候选数统计。[注册](XCore/xcore/context.py) · [事件总线](XCore/xcore/events.py)
- Chromium 工作台的并行验收用例按线程获得独立的模拟模型回复，历史断言读取当前会话，在收到流式事件后实际重载。工作台、审批恢复、活动流重载和目录翻页四项并行通过。[测试服务](XBotv2/web/e2e/real_server.py)

本轮生产代码净减 101 行。线程启动、AgentLoop、存储与插件联合检查 173 项通过，事件总线与启动边界联合检查 163 项通过，TUI 订阅和会话切换 113 项通过，最终目录分页和配置 26 项通过。Web 261 项回归、TypeScript 编译和架构检查通过。测试批次有交集。

## 10. Python 路径合并

上一轮清理已推送到 c3b76cb3。本轮仅改 Python 实现和回归，生产代码删除 560 行、增加 197 行，净减 363 行。

- 会话与工作区事件共用现有回放池的订阅生命周期。等待、取消和关闭都由回放窗口管理，关闭进程回放池会唤醒两类空闲订阅。记录位置和游标过期错误仍由各自的事件流解释。对照试验中，实际产品使用的 512 帧窗口以 deque 读取中间条目更快，因此沿用 deque 和现有内存预算。[共享回放](XBotv2/session/impl/replay.py) · [关闭回归](XBotv2/session/tests/test_replay_pool.py)
- TUI 翻页直接使用 Timeline 已算出的窗口范围，向前和向后各行进半页，定位从离目标较近的端点开始。删除单独的窗口计算、锚点函数和测试专用生产入口。会话和线程选择共用一条翻页流程，删除了命令入口之后的重复转发及无调用的代理和模型选择方法。[窗口](XBotv2/tui/impl/timeline.py) · [挂载计划](XBotv2/tui/impl/view/plan.py) · [选择器](XBotv2/tui/impl/app.py)
- AgentLoop 将超时与其它模型错误接到同一套失败 Hook 处理，分别保留超时提示、日志和异常结果。HTTP 打开会话与线程共用可选历史返回逻辑，空闲中断直接构造最终响应。[模型失败](XBotv2/agentloop/impl/engine.py) · [会话 HTTP](XBotv2/session/impl/protocol.py) · [输入 HTTP](XBotv2/agentloop/impl/client_http.py)

TUI 全套 956 项通过。HTTP、模型和压缩等联合套件 187 项通过，最终共享回放与本地 SSE 复验 23 项通过。真实终端和本地服务共 8 项通过，覆盖长历史翻页、流式跟随、窗口尺寸变化、切会话、线程选择和供应商及模型命令。架构检查通过。各测试批次有交集。

## 11. Python 瘦身与三端验收

本轮从 `f0ddd1c4` 开始，XBotv2 生产代码删除 595 行、增加 300 行，净减 295 行。终端的后台任务和待发送输入使用同一套按 ID 更新的列表，只有顺序变化时才移动行。会话实时更新和历史回放共用用户消息、助手消息和工具结果的构建逻辑，保留工具失败详情和媒体引用。设置中的三种 YAML 节点编辑共用应用流程，查看只读变量时保留配置列表的键盘焦点。任务插件共用创建与修改的字段校验，后台任务共用事件发布逻辑。

HTTP 打开会话和线程由同一处按需读取历史。编辑队列后复用已经定位的运行时，查询排队输入时跳过无关的执行记录读取。ACP 创建和恢复直接订阅已打开的线程，`load_session` 沿历史游标做正序回放。等待编辑器审批的交互随事件流取消或回收，因此取消对话时可以及时结束请求。审批和提问的期限继续由各自的运行时服务管理。Python 验收脚本使用现有 Teams 操作接口及工具发现，删除了已移除的存储缓存指标引用。

真实验收使用 OpenCode Go 的 `deepseek-v4.1-flash`。HTTP 创建账本、完成 shell 审批和人工提问。ACP 通过 SDK 和 stdio 恢复同一会话，写入单元测试并执行，回答一项提问，并在未回答 shell 审批时取消下一轮。真实终端 TUI 再次恢复，粘贴后提交任务，在界面批准两次 shell 调用，把合计从 27 更新到 35。独立运行生成的 8 个账本测试全部通过。终端这一轮显示 20 秒、56,887 输入 token、1,224 输出 token、96% 缓存命中。随后实测工具发现、两个任务的完成、后台 shell 的退出结果和 Explorer 子代理只读校验。手动压缩将估算上下文从 11,821 降到 7,641 token。重启后从轨迹读到已保存的压缩摘要，原对话可读，模型完成下一轮验证并读出合计 35、限制 30。

另用本地回环模型测试安装后的 CLI、Unix socket、附件字节与重启后接续。打开 SSE 时发送 SIGTERM，服务约 229 毫秒退出，随后可重新取得会话写租约。浏览器插件沿用已有 Chromium。验收范围为 Python、XCore、TUI、HTTP/SSE 和 ACP。

最终全量回归共 2,127 项通过。插件、XCore 和验收脚本 635 项，核心及集成 484 项，TUI 单元 957 项，真实终端与本机服务 51 项。架构边界检查和 `git diff --check` 通过。
