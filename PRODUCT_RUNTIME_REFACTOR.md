# XBot Python 产品与架构重构方案

审计基线为 Python `b96d3321` 与本地 C++ `8d261d78`。产品由两个独立的 Agent Runtime 组成。各自拥有插件组合、生命周期和执行路径，面向客户端采用同一套 HTTP 合同，底层采用共同的持久化格式和可移植配置。跨端读取并继续一段历史是验证数据互通的用户旅程。C++ 工程清单见[配套报告](../xbot_cpp/PRODUCT_RUNTIME_REFACTOR.md)。

## `dev-prod` 实施进度

本轮发布范围以新建公共数据根为准。旧格式兼容与迁移移出验收，以下旧数据实测保留为历史记录。备份、完整性校验、写锁和中断恢复继续覆盖当前格式。

共享会话的 `/compact` 在空闲时立即保存压缩后的模型工作集。原有日志和工具审计仍可读取。活跃回合中的压缩随其成功完成的工作集保存。用本轮安装包在源码目录外做双向交接，两端在对方执行 `/compact` 并退出后，第一次续聊请求都带上已保存的摘要和最近一轮。原日志前缀字节一致，两个方向在续聊前都只有一次摘要生成。 [Textual 交给 Maya](../.cache/xbot-dev-prod/release-closure-PHnxSWPV/compact-textual/sessions/release-compact/threads/main/rollout.jsonl) · [Maya 交给 Textual](../.cache/xbot-dev-prod/release-closure-PHnxSWPV/compact-maya/sessions/release-compact/threads/main/rollout.jsonl)

两端新增 `xbot doctor`。它使用各自实际启动的配置解析器，检查配置层、数据目录访问、共享清单、所选模型和凭据状态、插件声明以及 Linux 沙箱程序。`--json` 提供共同字段，阻塞问题返回 2，只有警告时返回 0。`--session` 加入指定会话的配置覆盖层。两端 CLI 均通过了空目录、有效供应商、缺凭据、未知供应商、损坏的工作区 YAML 及已有共享根的检查。凭据和请求头值未出现在输出中，数据根没有新增文件，共享清单字节一致。供应商连通性、插件实际加载和沙箱执行需要运行时验收。 [使用说明](README.md#quick-start) · [现场数据清单](../.cache/xbot-dev-prod/doctor-check-kqlj02us/store/store.json)

两端优先统一同一用户动作的工具名称、参数、权限和结果。Python 有额外的 `path`、丰富的 `read` 模式、网页与交互浏览器；这些能力各自解决路径整理、文件和媒体检查、公开资料读取与动态页面操作，保留并按任务披露。任务板、后台进程、子 Agent、团队在 C++ 已有合并入口，后续统一各自的动作语义和可见结果。标题、历史、压缩和申请权限继续由所属插件按需提供。

Python wheel 提供 `xbot-web-tools`，通过 MCP stdio 复用 `web_search` 和 `web_fetch`。worker 沿用 Python 浏览器插件的 DDGS、HTTPX 和 Trafilatura，按公共 URL 策略验证跳转和 TLS。现场通过既有 SOCKS 代理取得公开示例页正文。交互浏览器仍由 Playwright 插件负责。

模型常用的后台作业入口收敛到 `job`，提供 `list/get/wait/cancel`。它只管理调用线程的任务，列表仅返回元数据，等待或读取可返回退出码和已有输出引用。旧 shell 子工具放入按需目录，长输出仍可按页查。读取文本在截断处提供下一次 `offset` 和 `char_offset`，修改路径的移动、删除和覆盖按正式配置要求批准。只读网页工具放入 `web` 组，交互式浏览器保持独立组。

默认 `once` 请求在两端各公开 8 个工具。Python 与 C++ 一样通过 `goal` 读写线程目标，旧的分立目标工具和主动通知按需发现。用同一份发布工作区脚本驱动两个正式 CLI，在本机协议夹具上逐步核对中文续读、创建目录、后台命令及退出码。拒绝移动命令时原文件留在暂存目录。 [Python 会话](../.cache/xbot-dev-prod/shared-workspace-tools-y_geiche/python/data/sessions/20261126-125604-34fe/threads/main/rollout.jsonl) · [C++ 会话](../.cache/xbot-dev-prod/shared-workspace-tools-y_geiche/cpp/data/sessions/01a21635-fc16-7881-91d4-04d6c3cf4fda/threads/agent/rollout.jsonl)

合并任务板前，默认服务的完整工具目录实测为 Python 46 项、C++ 17 项。Python 的差额主要来自九项 Playwright 工具、分立的 shell/目标/任务/子 Agent 操作，以及历史、压缩、权限和会话交互。会话和权限能力保留各自的 owner，模型按需使用。浏览器继续作为可选能力。示例、插件开发和实现专用工具留在各自运行时的目录。C++ 配置 Web worker 后追加已有的 `web_search`、`web_fetch`。

两端任务板共用模型工具 `todo`、人工命令 `/tasks` 和 HTTP 读取操作 `task.board`。首次验收分别使用两端的原生 SQL。模型按需发现工具，创建发布任务和依赖，拒绝依赖环、提前开工和提前完成。进程关闭后，Textual 与 Maya 各自重开会话，用 `/tasks` 看到相同的阻塞关系，随后完成前置并开始交付。Python 保留已完成任务详情。 [Python 会话](../.cache/xbot-dev-prod/common-task-board-0l1o_4m9/python/sessions/task-board/threads/main/rollout.jsonl) · [任务板合同](XBotv2/todolist/doc/design.md)

新建公共数据根的 `main` 线程把任务增量写入会话日志，沿用会话写锁和 revision。用 Python 创建两个任务和一条依赖，关闭后由 Maya 重开查看阻塞，再用 C++ 完成前置并启动交付。Python 重新打开后读到活动任务和 C++ 完成的归档任务。五条有效变更保持连续 revision，被拒的修改没有进入日志，两端 `session verify` 均通过。原生任务板仍可在各自的 SQL 后端使用。 [共同会话](../.cache/xbot-dev-prod/shared-task-handoff-v7m02965/store/sessions/task-board/threads/main/rollout.jsonl)

用 Python `44b43fb7` 的离线 wheel 与 C++ `c72fbc9` 的现有 build 安装候选，在源码目录外用两个正式 `xbot once` 依次操作同一任务板。Python 建立任务，C++ 沿用原任务 ID，继承原工作区并写入、读回发布检查回执。两端验证了同一份会话，两个任务均完成。此次使用本机协议夹具。 [安装版会话](../.cache/xbot-dev-prod/shared-task-handoff-rqrn5yf_/store/sessions/task-board/threads/main/rollout.jsonl) · [工作区回执](../.cache/xbot-dev-prod/shared-task-handoff-rqrn5yf_/work/verification-receipt.txt)

两端模型按需加载 `subagent` 和 `interact`，HTTP 客户端共用 `subagent.spawn/list/interact`。父线程实测派发一次工作区核对，等待子 Agent 读到实际文件，再用同一线程 ID 跟进。两个终端各自重开后用 `/thread reviewer` 查看了跟进结果。中断正在运行的后续任务后，两端以原输入 ID 读回 `cancelled`。两端也验证了等待会覆盖该线程已排队的跟进。等待、关闭、恢复与中断都限定在直接子线程，已经核对兄弟线程的控制请求被拒。此次验收分别使用原生会话存储。 [Python 父会话](../.cache/xbot-dev-prod/common-subagents-pxk60_ap/python/sessions/coordination/threads/main/rollout.jsonl) · [Python 子会话](../.cache/xbot-dev-prod/common-subagents-pxk60_ap/python/sessions/coordination/threads/reviewer/rollout.jsonl)

新建公共数据根可交接子线程。`child.saved` 保存线程 ID、父线程、Agent、模型和已完成历史，只追加自上个版本变化的历史后缀。Textual 所在运行时创建子任务、读工作区文件并跟进，Maya 打开同一个 `reviewer` 后继续，随后 Python 读回两端历史并完成下一轮。Maya 再次打开可读到最终结果，两端离线校验通过，主线程保留独立历史。修复了 Textual 恢复时 XCore 提前结束插件启动的问题。 [共享会话](../.cache/xbot-dev-prod/shared-child-handoff-lp40u4b0/store/sessions/coordination/threads/main/rollout.jsonl) · [使用说明](XBotv2/subagents/doc/design.md)

公共数据根用 `child-input-checkpoints` 记录子线程输入的排队和实际开始。完成输入与更新历史写在同一条记录。两端终端启动时提示中断数量，可在主线程用 `/recover-children [thread-id]` 核对原输入 ID、执行阶段和文本预览。两个方向分别在一条已开始、一条排队时终止夹具运行时，对端显示两种状态并保留原线程 ID。只有显式提交的新输入进入模型，两端离线校验通过。 [Python 交给 Maya](../.cache/xbot-dev-prod/shared-child-handoff-nz1q2n5s/store/sessions/coordination/threads/main/rollout.jsonl) · [Maya 交给 Python](../.cache/xbot-dev-prod/shared-child-handoff-qhk1qkp2/store/sessions/coordination/threads/main/rollout.jsonl)

`child-tool-checkpoints` 将子线程的工具发出、结果、退出码、输出和工作区差异接入原有审计。两端用本机夹具分别中断正在运行的子线程。接手端用 `/recover-tools` 读回退出码 7 和完整短输出，用 `/changes` 打开带 SHA-256 的实际文件差异。已经发出且没有结果的调用标为结果未知。恢复后的子 Agent 按需发现 `recover_tools`，读取自身线程的工具记录再继续，原工作区标记只写入一次。 [Python 交给 Maya](../.cache/xbot-dev-prod/shared-child-handoff-gqyoo0n6/store/sessions/coordination/threads/main/rollout.jsonl) · [Maya 交给 Python](../.cache/xbot-dev-prod/shared-child-handoff-wv15jc0w/store/sessions/coordination/threads/main/rollout.jsonl)

团队工具统一为 `team`，在 `subagents` 组按需发现。两端都以同一组动作建组、管理成员、发帖和读取，管理操作支持 revision，发帖支持幂等重试及逐成员投递回执。Textual 与 Maya 分别让子 Agent 读取工作区文件，再向该线程发帖，切至子线程查看通知，重开原会话读回板消息。同一 HTTP 客户端读取了两个终端各自保存的团队和板消息，过期更新均返回 HTTP 409。[Textual 子线程](../.cache/xbot-dev-prod/team-terminal-m9_03ni4/python/data/sessions/20261126-153126-ac35/threads/reviewer/rollout.jsonl) · [Maya 子线程](../.cache/xbot-dev-prod/team-terminal-m9_03ni4/cpp/data/sessions/01a216c4-5d11-7bce-8a0a-0801d1bb4d2d/threads/reviewer/rollout.jsonl)

新建公共数据根启用 `team-boards`。 `teams.changed` 将成员修订、消息和操作回执写入原会话日志，使用既有写锁和恢复流程。Textual 建组、让子 Agent 检查工作区并发帖。Maya 重开后查看原子线程和消息，保留成员及标识，修改板名并追加回执。Textual 接手时读到同一团队和完整消息。跨运行时重试保留原消息 ID，改写同一操作返回 HTTP 409，已接受的通知复用原回执。两端离线校验通过。 [公共会话](../.cache/xbot-dev-prod/shared-team-handoff-ks4rsols/store/sessions/release-coordination/threads/main/rollout.jsonl)

从 Python `ca0661ba` 和 C++ `5f918a3` 重新生成 Linux 安装候选。在源码目录外由 Textual 写入草稿，Maya 重开、选择带图像标记的模型、打补丁并经批准执行检查。Textual 重新打开同一会话，读到具体文件差异和命令退出码 0。两端的数据校验通过。Python wheel 用现有锁和缓存离线装配，80 个安装包通过兼容检查。C++ 沿用唯一 build 安装。跨端共用模型声明范围仍取两端已实现模态的交集，Python 当前只为 OpenAI Chat 与 Anthropic 实现图像输入。 [共享会话](../.cache/xbot-dev-prod/release-aligned-bYM2ae/installed-release/store/sessions/2254d16649ea44a89b06343df2f5782d/threads/main/rollout.jsonl) · [Python 安装](../.cache/xbot-dev-prod/release-aligned-bYM2ae/python-install.log) · [C++ 安装](../.cache/xbot-dev-prod/release-aligned-bYM2ae/cpp-install.log)

Maya 在同一会话依次使用 Chat Completions、Anthropic Messages 和 Responses，并在重启后继续使用原有的图片、PDF、工具媒体、Word 和 CSV。切到 Anthropic 后，终端指出历史中不兼容的 CSV，切回 Responses 后继续了原会话。本机协议夹具核对请求字节，Python 和 C++ 的离线完整性校验都读取到同一会话的 28 条记录和 5 个对象。 [Maya 多模态配置](../xbot_cpp/docs/model-providers.md) · [共享会话](../.cache/xbot-dev-prod/cpp-multimodal-shared-8f2u65ft/oai/sessions/01a2174b-64ed-7b8b-81a7-677ace309c31/threads/main/rollout.jsonl)

首批闭合本地首启和 `once` 续聊。内置 mock 无需在线凭据，可以用同一数据根重开会话并继续发送。CLI 为每次提交生成独立输入身份，成功退出等待该输入的持久完成事件。失败和取消有各自的退出状态。MiniMax、DeepSeek 通过 `api_key_env` 在使用时读取凭据。回归覆盖无凭据首启、保留已选模型的续聊，以及在模型工具流程中失败后的退出状态。以下现场记录和缺口描述沿用审计基线。

Python 应用 wheel 已内置自研 XCore，保留现有 `xcore` 导入名，发行依赖中已移除单独的 `xcore`。用锁定依赖装配的独立环境通过安装检查，在仓库外的工作目录以安装后的 `xbot` 创建并保存 mock 会话。 [开发与发布](XBotv2/docs/development.md)

从本地提交 `b720d1e9` 导出源码并离线打包。安装环境的 81 项依赖通过兼容性检查，两个安装版在源码仓库外共用同一会话，C++ 继承工作区后成功读取实际文件。 [安装版交接会话](../.cache/xbot-dev-prod/installed-handoff-hxcghsov/store/sessions/57d805a37aab4625afbcedb7b533b6ed/threads/main/rollout.jsonl)

用 Python `a04c248b` 和 C++ `485772d` 生成 Linux 安装候选。Python wheel 从 Git 导出构建，内置 XCore，按 `uv.lock` 离线新装，独立环境中 80 个已安装包通过兼容性检查。C++ 从现有 `build` 安装到新前缀。验收从源码目录外启动两个安装版，Textual 创建会话并写入草稿，Maya 沿用保存的工作区、Agent 和模型，应用补丁并在用户批准后运行检查命令。Textual 重开读到差异与退出码 0，两端离线校验通过。本候选覆盖 Linux CLI 与两套终端，Web 资源为可选构建项。 [共享会话](../.cache/xbot-dev-prod/release-candidate-ciksWeg5/store/sessions/e94f1dc42b0246b99ab8935ef3f80fae/threads/main/rollout.jsonl) · [Python 安装检查](../.cache/xbot-dev-prod/release-candidate-ciksWeg5/python-install.log) · [C++ 安装日志](../.cache/xbot-dev-prod/release-candidate-ciksWeg5/cpp-install.log)

Python 插件可以在自己的 wheel 中声明 `xbot.plugins.v1` 入口与依赖，安装后由用户通过 `pip:<id>` 显式启用。公开的 `PluginFacet` 同时声明配置类型、激活函数和服务依赖。仓外安装的独立插件 wheel 已通过 `pip check`，正式 `xbot` 入口读取了其 Pydantic 配置并执行了插件工具。 [插件入门](XBotv2/docs/getting-start.md)

Python 基础 wheel 保留 `web_search`、`web_fetch` 和 `xbot-web-tools`。安装 `xbotv2[browser]` 后才注册交互浏览器工具。Python 3.13 的两套独立离线安装分别有 77 项和 80 项包通过依赖检查，并核对了实际工具目录。基础版的 MCP worker 可通过 stdio 启动。两端最新安装候选在仓外共用会话完成草稿、补丁、审批、命令检查和重开审阅，双方离线校验通过。Python 3.11 离线安装缺少已锁定的 lxml 缓存，Chromium 动态操作仍待用当前可选包复验。 [安装版交接](../.cache/xbot-dev-prod/release-browser-extra-x5HyDnTJ/handoff/store/sessions/26bbeca6a5cf4c44b9270d2d849fc08e/threads/main/rollout.jsonl) · [基础版安装](../.cache/xbot-dev-prod/release-browser-extra-x5HyDnTJ/python-install.log) · [浏览器版安装](../.cache/xbot-dev-prod/release-browser-extra-x5HyDnTJ/browser-install.log)

插件 YAML 的原文和 revision 来自同一次读取，Python 与 C++ 使用相同的文档锁文件和 SHA-256 revision。保存前校验并在持锁时比较 revision，保留注释和引用，拒绝重名键和过期草稿。 [配置实现](XBotv2/config/impl/plugin_catalog.py)

公开配置操作与 Textual 的原始 YAML 编辑共用保存校验。保存只核对 YAML 和声明格式，保留原文及文档 revision。插件配置、供应商和模型引用由各自 Runtime 在加载时解释。Textual 显示文件路径，格式无效时保留草稿并提示错误位置。 [配置操作](XBotv2/docs/http-api.md#plugin-configuration)

F2 默认打开插件 YAML，仍可切换到其他资源。即使当前作用域还没有覆盖文件，编辑器也提前显示首次保存的路径。真实终端从另一目录打开共享会话，Textual 读回 Maya 首次保存的工作区 YAML，并首次保存会话 YAML。已核对显示的路径和实际写入一致，全局配置保留原始字节。 [工作区 YAML](../.cache/xbot-dev-prod/overlay-target-1woyqw6i/work/.xbot/plugins.yaml) · [会话 YAML](../.cache/xbot-dev-prod/overlay-target-1woyqw6i/store/sessions/01a214d0-3a61-721e-85a1-b30e4b0d6aed/config.yaml)

Python 的 Agent Markdown 编辑沿用文档锁，revision 绑定读到的源字节。已核对并发锁、文件大小和时间戳均相同的外部编辑，以及保留 CRLF 的原文保存。共享会话中的全局 Agent 定义从共享根读取和保存。 [Agent 编辑](XBotv2/agents/impl/resources.py)

共享根和工作区现在使用同一套 `.agents/*.md` 发现规则。实际从 Python 选中工作区 `reviewer`，Maya 在其他目录打开同一会话并沿用该 Agent。随后用 Maya F2 修订工作区正文，Python 重开后采用新提示词。三个本地 mock 回合都只发布 `read`，全局定义和插件 YAML 均保留原字节。 [共享会话](../.cache/xbot-dev-prod/common-agent-markdown-qh2agbrn/store/sessions/82dd29b8fdca4d4497d525409763ff13/threads/main/rollout.jsonl) · [共享定义用法](XBotv2/agents/doc/design.md)

共享 Agent 已执行 `limits.max_turns` 与 `limits.max_tool_calls`。Python、Maya、Maya、Python 通过 `once` 在同一会话完成四个回合，工具日志每回合只记录一次文件读取，超出额度的调用得到明确的工具结果。两端各自关闭工具再请求一次进度答复，并保存本轮工作集。Python 也能读取 C++ 历史中详情为空的工具错误。两端离线校验通过。 [共享会话](../.cache/xbot-dev-prod/shared-agent-limits-kst5jwic/store/sessions/2d2dd6bd16e34f5895e3d780582b4aaa/threads/main/rollout.jsonl)

默认目录加入 `opencode-go`。Go 请求使用当前会话身份生成 `x-opencode-session`，同一会话共享适配器，不同会话使用各自的请求头。使用正式 CLI 和 DeepSeek V4.1 Flash 完成了工作区文件读取任务，工具执行与最终答复均由运行时保存。 [本轮会话](../.cache/xbot-dev-prod/python-go/sessions/20261125-125049-0fd7/threads/main/rollout.jsonl)

`xbot session export/import` 已支持两端迁移文本与工具工作集。用原生 Go 会话的已存历史双向验收，目标端以本地 mock 续聊。导入生成新会话，保留消息、工具身份和模型观察。附件、审批、后台任务及完整审计留在源数据。`once` 的标准输出现在只包含已完成的最终答复，执行过程走标准错误和原生会话。 [工作集实现](XBotv2/agentloop/impl/workset_exchange.py)

`xbot session init` 可以创建 `xbot.session-store/1` 数据根。Python 和 C++ 的常规 `once` 用同一会话 ID 交替写入，C++ 回合的文件读取结果随后被 Python 继续使用。验收还覆盖两端竞争同一写锁，以及 Python 接管 C++ 会话时恢复部分写入的末尾并标记未完成输入。原生运行时各自保留审计投影，跨端审批和后台任务仍按第 6 节推进。 [共享日志](../.cache/xbot-dev-prod/shared-python-J2SE13/store/sessions/b4dc96f2429c467c862a93a5ea19a350/threads/main/rollout.jsonl) · [共享存储实现](XBotv2/persistence/api/shared_store.py)

新建的共享数据根支持 SHA-256 文件对象。用 Python → C++ → Python 交替续写一份会话，两端的完整长命令输出都以内容哈希保存在同一根下，并能在两种原生投影验证文件字节。早期文本根仍可原样打开。 [共享文件会话](../.cache/xbot-dev-prod/shared-blobs-8xbx7yuc/store/sessions/208a4e698b41492b9eb0c73df8c2e516/threads/main/rollout.jsonl)

Python 的目标控制新增 `/goal start` 与 `/goal complete`。Agent 通过 `update_goal` 保存具体进展和下一步，成功回合的同一检查点只调度一次。完成普通待办仍需 Agent 或用户明确结束目标。已覆盖重启停启、后台任务等待、压缩后继续及各步模型用量归属。 [目标契约](XBotv2/goal/doc/design.md)

新会话默认以首条用户消息生成本地标题。需要模型标题时可显式开启 `model_caption`。真实 Textual 终端验证了首轮直接执行当前工作请求，shell 获批后才产生文件，交互与工具结果保存在原会话。 [标题配置](XBotv2/caption/doc/design.md) · [终端会话](../.cache/xbot-dev-prod/textual-workflow-qckijqza/data/sessions/20261125-141939-b786/threads/main/rollout.jsonl)

Textual 与 Maya 的输入快捷键已对齐。Enter 排到下一回合，Ctrl+Enter 进入当前回合的下一模型步骤，Textual 也支持 Alt+S。真实终端验收同时看到排队和中途纠正的两条输入，并核对服务端分别接纳为 `next-turn` 与 `next-step`。连接尚未就绪时，Textual 保留未发送文字。 [Textual 交互说明](XBotv2/tui/doc/design.md)

Textual 用 `context(source)` 展示上下文注入。收到的客户端诊断按级别显示为 `warning(source)`、`error(source)` 或 `debug(source)`。状态栏可在 `textual-tui.config.status_line` 设置顺序，默认是模型、剩余上下文、工作区和插件状态。审批与断线提示始终保留，窄窗口按可用宽度显示其他项目。 窄窗口会用简写保留上下文余量，`~` 标记估算。 [状态栏实现](XBotv2/tui/impl/view/status_bar.py) · [Codex CLI 参考](https://learn.chatgpt.com/docs/developer-commands?surface=cli)

`/debug` 在终端显示 `debug(client)`，包含会话、线程、活动状态、事件游标、队列和待处理交互。实际终端在模型请求未完成时，正确显示一条排队、零条待确认提交。放行后两条输入都成功落盘，供应商请求和共同历史里均无诊断命令。模型不可用时仍能从客户端查看诊断。 [终端说明](XBotv2/tui/doc/design.md) · [共享会话](../.cache/xbot-dev-prod/client-debug-k5n4hyef/store/sessions/01a214d0-3a61-721e-85a1-b30e4b0d6aed/threads/main/rollout.jsonl)

Textual 的 `/context` 查看当前 Runtime 中此线程最近一次 Agent 模型请求。显示模型、按角色统计的消息、提示词来源、进入请求的压缩摘要数、工具数量和输入 token 估算。`/context tools` 展开实际工具名称。真实终端文件任务中，命令显示的 4 条消息与 27 个工具逐项对应本地供应商接收到的请求。随后在同一会话执行 `/compact`，下一次请求携带压缩摘要，命令显示 1 条。摘要面板只保留元数据，随线程运行时释放。 Agent Loop 回归按默认本地标题运行，修复了旧 fixture 对额外模型标题请求的依赖。 [终端会话](../.cache/xbot-dev-prod/request-context-terminal-3hcotdwu/Textual/sessions/20261126-053024-b724/threads/main/rollout.jsonl)

Textual 输入区接受多行粘贴，保留换行和中文，按 Enter 确认后提交。`/copy` 复制最近一条已完成的回复，需要时从产品历史读取全文。Ctrl+C 在有选区时复制选区。 实际在 70×24 终端一次粘贴 1,002 行文本，共 111,035 个 UTF-8 字节。输入区始终在草稿内显示光标附近，按 Enter 后只接纳一次。完整原文保存为共享文件对象，已核对中文、emoji、Tab 和最后一个换行。用 tmux 剪贴板核对了 `/copy` 的完整中英文回复。 [本次会话](../.cache/xbot-dev-prod/long-paste-terminal-sso58mq1/Textual/sessions/198cb1f9d38c47fca616c49e40b599e2/threads/main/rollout.jsonl) · [交互说明](XBotv2/tui/doc/design.md) · [粘贴回归](XBotv2/tui/tests/test_view_composer.py)

应用和传输日志以带毫秒的 UTC 时间开头，按级别和来源标注，记录末尾显示代码位置。沿用原有轮转、模块级过滤、会话关联字段和脱敏。已在本轮 Textual 终端运行生成的日志中核对新格式。 [日志输出](XBotv2/log_output.py) · [本次原生日志](../.cache/xbot-dev-prod/shared-navigation-terminal-iukq8iuy/store/logs/xbotv2.log)

本地和共享数据根均通过终端验收。默认供应商名称无法解析时，Textual 显示 `warning(model)`，底栏持续显示 `Model unavailable · F2 settings`，并保留未发送的输入。F2 可修改对应数据根的全局 YAML，F5 重载后采用修正的供应商。断开会话时界面仍可渲染本地提示。 [修复后会话](../.cache/xbot-dev-prod/runtime-reload-terminal-tmxp4z73/Textual-native/sessions/20261126-052329-ba1c/threads/main/rollout.jsonl) · [本地配置](../.cache/xbot-dev-prod/textual-model-recovery-_w47i9if/native/config/plugins.yaml) · [共享配置](../.cache/xbot-dev-prod/textual-model-recovery-_w47i9if/shared/config/plugins.yaml)

原生与共享本地终端现在都能在保存设置后用 F5 重载。本轮两端分别从无法解析的默认供应商开始，在 F2 修改 YAML 后回到原终端重载。四条现场流程都保留了工作区和带中文、换行、缩进的草稿，按 Enter 后才发送，已逐字核对各自原生会话。共享流程维持同一个会话 ID，两端离线校验通过。Maya 原生首次提交前会恢复内存会话原身份，避免重载时要求恢复尚未落盘的会话。 [原生会话](../.cache/xbot-dev-prod/runtime-reload-terminal-oriej_ub/Textual-native/sessions/20261126-042959-c0c0/threads/main/rollout.jsonl) · [共享会话](../.cache/xbot-dev-prod/runtime-reload-terminal-oriej_ub/Textual-shared/sessions/108b28c469e24a618d233a9c10b6e367/threads/main/rollout.jsonl)

连接前的 F2 支持启动工作区，以及已保存或已固定的共享会话的工作区和会话覆盖层。已从不同目录启动 Textual，修正启动工作区的配置。也恢复了原先只由 C++ 写入、尚无 Python 投影的共享会话，F2 修正它的会话 YAML 后，Textual 重开并读回 C++ 的历史。两次现场都核对了全局 YAML 保持原字节。 [工作区配置](../.cache/xbot-dev-prod/scoped-recovery-f_rf6tnf/workspace/.xbot/plugins.yaml) · [共同会话配置](../.cache/xbot-dev-prod/scoped-recovery-f_rf6tnf/shared-session/sessions/01a2132e-b763-7826-b54a-54baca17e0ca/config.yaml)

外部改坏全局 YAML 时，Textual 在本地打开对应文件的编辑页并显示 `warning(config)` 和行列。会话加载工作区 YAML 失败时，正常界面显示同样的诊断，F2 仍可定位原文件。真实终端核对了无效保存保留原文件，修正时保留注释，随后通过常规入口重开。修复页与普通设置共用 revision、文档锁和原子写入。 [全局配置](../.cache/xbot-dev-prod/syntax-repair-l2jmx3ie/textual-global/data/config/plugins.yaml) · [工作区配置](../.cache/xbot-dev-prod/syntax-repair-l2jmx3ie/textual-workspace/workspace/.xbot/plugins.yaml)

首次配置可在两个终端执行 `/setup <provider> [API_KEY_ENV]`。命令打开全局 YAML 草稿，保留已有注释和配置，凭据只引用环境变量名。Ctrl+S 保存，F5 应用。Textual 修复了空白会话重载时尝试从磁盘恢复而失联的问题。两端从全新数据根开场，只配置 `opencode-go`，在本机协议夹具上核对工作区文件读取、凭据环境引用和实际会话请求头。 [Textual 会话](../.cache/xbot-dev-prod/provider-setup-terminal-ds9kdliv/python/sessions/20261126-161057-0825/threads/main/rollout.jsonl) · [Maya 会话](../.cache/xbot-dev-prod/provider-setup-terminal-ds9kdliv/cpp/sessions/01a216e8-7643-7ca6-a28a-b5cdff9fe9b5/threads/agent/rollout.jsonl)

两端设置编辑器可用 F4 查看本次草稿与保存版本的差异，Ctrl+S 明确提交。F2 返回聊天并保留设置草稿，重载前可回到原编辑器保存或丢弃。实际由 Textual 和 Maya 先后编辑同一份全局 YAML。另一个写入者更新文件后，两端均拒绝用旧版本保存并继续保留草稿，Ctrl+D 重读最新文件后可编辑再保存。已逐字节核对原始注释、外部修改和两端确认保存的内容。 [共同配置](../.cache/xbot-dev-prod/settings-review-terminal-w08336cd/store/config/plugins.yaml)

两端可用 `/agent-new <name>` 从设置编辑器创建工作区 Agent。预览沿用现有差异视图，保存时由 Agent 解析器校验，原子创建可保留同时写入的同名文件。Textual 切换角色时将模型及回合、工具调用上限一并交给现有执行器。两个终端分别保存了一个只启用 `read` 的角色，随后在同一共享会话里用对方编写的角色和 OpenCode Go 读取任务文件。 [共享会话](../.cache/xbot-dev-prod/agent-new-terminal-n37somj5/shared/sessions/workspace-agents/threads/main/rollout.jsonl)

F2 的 YAML 编辑器新增节点视图。Ctrl+O 从当前草稿列出映射和列表节点，Enter 跳到原文的行列。保存继续使用原文和 revision，保留未改动的注释、缩进和引号。真实终端中，Maya 定位并保存嵌套供应商端口，Textual 读取同一文件，再从节点视图跳回原文修改。最终文件除目标端口外与初始字节一致。 [共享配置文件](../.cache/xbot-dev-prod/config-node-terminal-xb3ybgmc/store/config/plugins.yaml)

节点视图可以用 `e` 编辑所选节点的单行值。Enter 只更新当前草稿，Ctrl+S 使用现有 revision 保存。真实终端中，Maya 拒绝了缺少结束引号的输入，随后保存有效值。Textual 读回同一文档并继续修改。两端都核对了 Enter 后磁盘内容保持原字节，以及保存后除目标字面值外没有变化。锚点、别名和多行值仍通过原文编辑。 [共享配置文件](../.cache/xbot-dev-prod/config-scalar-terminal-4wg3v4rm/store/config/plugins.yaml)

两端节点视图支持 YAML 列表条目的新增、删除和重排。`a` 追加到选中的列表，或在选中条目后插入。`d` 删除条目，Alt+↑ 和 Alt+↓ 移动条目。真实终端中，Maya 重排和新增供应商模型后，Textual 打开同一份 YAML 并删除一项。每次保存前磁盘未变，保存后逐字节核对了条目、随条目移动的行末注释、原地保留的独立注释及周围原文。节点操作支持常见块列表和单行流式列表。 [共同配置文件](../.cache/xbot-dev-prod/config-list-terminal-kf1ee0a4/store/config/plugins.yaml)

节点视图也可编辑映射结构。在映射上按 `m` 输入单行 `key: value`，在已有键上按 Shift+M 添加同级键，按 `d` 删除这个键及其值。真实终端中，Maya 拒绝了重复供应商名称，保留输入框供修正，随后添加并保存新供应商。Textual 打开同一份文件，删除旧供应商及其嵌套配置。每次保存前文件保持原样，保存后逐字节核对了其他设置和独立注释。仍可从原文编辑锚点、别名和多行流式结构。 [共同配置文件](../.cache/xbot-dev-prod/config-mapping-terminal-u6z60965/store/config/plugins.yaml)

两端的配置源文件和启动修复页支持 Ctrl+F 查找字面文本。Enter 和 ↑ 在匹配之间循环，显示行列，Esc 回到该位置继续编辑。实际用含有中文和方括号的查询定位损坏配置，修好引号、重开并选中 YAML 声明的模型，再从 F2 找到注释原位修改。核对了保存前磁盘字节、保存后的完整原文和实际重开结果。 [Textual 配置](../.cache/xbot-dev-prod/config-find-terminal-final/python/data/config/plugins.yaml) · [Maya 配置](../.cache/xbot-dev-prod/config-find-terminal-final/cpp/data/config/plugins.yaml)

F2 中的权限和沙箱覆盖可用 F6 起草恢复继承，F4 审阅后用 Ctrl+S 应用。Textual 的即时覆盖以会话为单位，Maya 的即时覆盖以线程为单位。Textual 策略保存复用会话 YAML 的文档锁和原子写入，只保存覆盖项，并拒绝基于已变化的继承值保存。实际在 Maya 清除线程覆盖后读到会话层的 `network: false`。Textual 清除会话覆盖，保留原注释、CRLF 和供应商配置，Maya 重开同一会话后读到全局配置的 `network: true`。 [共享会话 YAML](../.cache/xbot-dev-prod/policy-inheritance-terminal-final/store/sessions/shared-policy/config.yaml)

共享会话层出现 YAML 语法错误时，同样能从修复页保存原文件。真实终端重开后读回了 C++ 写入的历史。两端 `once` 遇到损坏的全局 YAML 都返回退出码 2，并在标准错误指出文件和位置。 [共享会话配置](../.cache/xbot-dev-prod/syntax-repair-j25_tpw0/textual-shared-session/data/sessions/01a21343-04c6-7858-9c2a-3e672fdd1cf1/config.yaml)

LLM 在加载时逐个校验供应商定义。有效的供应商可以继续使用，选中有误的条目时会显示具体配置原因。分别用本地和共享数据根打开 Textual，修正了不在模型目录中的 `default_model`，重启后选中了修正的模型。两种原生应用也分别确认了含错误条目时仍可显式选择另一供应商。 [本地配置](../.cache/xbot-dev-prod/provider-definition-recovery-a3ding94/textual-native/config/plugins.yaml) · [共享配置](../.cache/xbot-dev-prod/provider-definition-recovery-a3ding94/textual-shared/config/plugins.yaml)

`/provider list` 在可用条目旁显示加载时的 `warning(model)`。在同一共享会话中，Textual 用仍可用的 `mock` 启动，通过 F2 修正一个备用供应商，重载后选用它完成回合。Maya 保留该选择并接续修好第二个条目。共享日志保存了两次选择和对应回合，YAML 的其他内容保持原字节。 [共享会话](../.cache/xbot-dev-prod/provider-catalog-warnings-auz_vell/store/sessions/01a214d0-3a61-721e-85a1-b30e4b0d6aed/threads/main/rollout.jsonl)

回合失败和提交失败分别显示 `error(runtime)` 和 `error(input)`。用本地供应商返回 HTTP 401，在 Textual 终端核对了可读错误，详细请求诊断留在运行日志。工具参数和结果各自展开并在块内滚动，宽 40 列时也可读到换行后的尾部，500 行结果展开后占 12 行。 [运行日志](../.cache/xbot-dev-prod/tui-model-failure-2xjophfs/textual/logs/xbotv2.log) · [界面回归](XBotv2/tui/tests/test_view_entries.py)

两端 CLI 可用 `session list` 找到原生会话和共享会话。Python 的 `once` 可执行已注册的运行时命令，例如 `/goal status`，并保留脚本所需的标准输出契约。目标新增用户指定的累计回合上限。达到上限时暂停，用户可用 `/goal resume --rounds N` 提高上限后恢复。`once` 处理一条显式输入，目标的自动续跑使用交互式入口。 [目标契约](XBotv2/goal/doc/design.md)

用 DeepSeek V4.1 Flash 在同一个共享会话完成发布接力。Python 只读执行检查，诊断出文档版本落后。C++ 直接续聊，通过 `edit` 修改唯一版本字段，并执行检查确认退出码为 0。Python 最初的工具说明要求包装预期失败，模型因此在 shell 里自行拼接退出码，工具显示成功。已修改两端 shell 说明与返回值，允许直接执行预期会失败的检查，并保留失败状态、退出码和已采集输出。 [原生共享会话](../.cache/xbot-dev-prod/go-product-task-k6m1m1tv/store/sessions/703c73e0b304450b9a2ce9e554c5a2bd/threads/main/rollout.jsonl) · [Python shell](XBotv2/coretools/impl/shell.py)

两端本地 TUI 可直接打开共享根的 `main` 线程。真实终端验收先在 Textual 排队并中途纠正，主输入和纠正归入同一回合。随后 Maya 直接读历史、沿用工作区并续写，Textual 最后读回 Maya 的回合。终端持有该会话的写锁，退出后交接。`session upgrade` 可为旧共享根开启交互；升级了上述 Go 数据根并核对原有日志哈希不变。多线程、会话级完整审计、跨端审批和任务恢复仍需完成。 [共享终端会话](../.cache/xbot-dev-prod/shared-textual-55w6lllv/store/sessions/9e001837a02348a38008b24d28424164/threads/main/rollout.jsonl)

新建或升级的共享根以 `input-checkpoints` 保存排队编辑和进入回合的事实。终端区分仍在排队、已进入回合和旧记录的阶段未知。升级保留已有日志，旧版本会拒绝含新能力的清单。 `/recover` 列出中断时仍在排队的纯文本预览，选中后从共享日志带回最后一次编辑的全文。草稿可继续修改，按 Enter 才作为新输入提交。原输入保留中断终态，并可在后续重开时再次找回。Maya 与 Textual 双向实测都在第二次重开时找回正文，核对中文、换行和行首缩进，并确认选择草稿时没有产生新的接纳记录。 [Maya 到 Textual](../.cache/xbot-dev-prod/shared-input-checkpoints-hdg2w4ci/maya-to-textual/store/sessions/01a2136a-0198-7389-bdeb-20ad48060c95/threads/main/rollout.jsonl) · [Textual 到 Maya](../.cache/xbot-dev-prod/shared-input-checkpoints-hdg2w4ci/textual-to-maya/store/sessions/01a2136a-350d-7dd7-927f-2fe5abf321d1/threads/main/rollout.jsonl)

以斜杠开头的恢复草稿也能作为普通消息发送。Textual 接手时用 `/exit` 开头的多行草稿验证。反向在 Textual 的队列编辑器粘贴 36 行，Maya 接手后从同一日志找回并发送，多行正文与原文逐字一致，随后仍可输入 `/exit` 退出。 [Maya 到 Textual](../.cache/xbot-dev-prod/shared-input-checkpoints-2mf56u0u/maya-to-textual/store/sessions/01a2136f-07b1-7737-a38e-286e38b871fa/threads/main/rollout.jsonl) · [Textual 到 Maya](../.cache/xbot-dev-prod/shared-input-checkpoints-o7hpwhu9/textual-to-maya/store/sessions/01a21377-3b5d-711e-9425-f9f36be66ccf/threads/main/rollout.jsonl)

共享根启用 `tool-checkpoints` 后，模型工具在权限通过、交给执行器前写入 `tool.dispatched`，返回后再写 `tool.finished`。`/recover-tools` 可查看共享 `main` 中已中断、取消或失败回合的最近 50 条工具记录，展示已确认的结果及可用退出码。只有派发记录时显示结果未知。真实终端双向验收中，第一次 shell 写入文件并返回 7，第二次写入文件后在返回前终止进程。对端两次重开都读到了两项事实，两个文件各写入一次。通过这组记录可以确认工具的执行阶段。 [Maya 到 Textual](../.cache/xbot-dev-prod/shared-tool-checkpoints-6n7b8xbp/maya-to-textual/store/sessions/01a21386-d88a-765a-9583-063703a953a2/threads/main/rollout.jsonl) · [Textual 到 Maya](../.cache/xbot-dev-prod/shared-tool-checkpoints-oxv_chdx/textual-to-maya/store/sessions/01a21387-cba0-798d-9c80-1941b15143c7/threads/main/rollout.jsonl)

共享主线程的 Agent 可从 `planning` 组发现 `recover_tools`，列出停工记录并按执行 ID 和字节偏移读结果。实际用 Textual 接续 Maya 保存的共同日志和文件对象，本地 mock 验收覆盖退出码 7、长输出的中文尾页及另一条调用的结果未知。按未知执行的 ID 展开详情时仍提示先检查工作区。原记录、输出哈希和工作区字节均保留。 [接续会话](../.cache/xbot-dev-prod/stopped-tool-review-textual-hzuiy4ix/store/sessions/01a21395-161a-7750-96d5-06a0856398bf/threads/main/rollout.jsonl)

共享根新增 `tool-output-references`。已返回的单个文本输出文件直接发布到共享内容对象，内联文本也存为按 SHA-256 寻址的对象。完成记录只含哈希和字节数。用 `/recover-tools <execution-id> [offset]` 分页读取前会校验大小和哈希。双向崩溃接手均核对了实际 shell 产生的 56,136 字节、跨页中文、文件尾和退出码 7。第二个调用在返回前中断，界面仍显示结果未知。两端的 `once` 也实测保留了已返回的短输出。 [Maya 到 Textual](../.cache/xbot-dev-prod/shared-tool-output-g90veq0m/maya-to-textual/store/sessions/01a21395-161a-7750-96d5-06a0856398bf/threads/main/rollout.jsonl) · [Textual 到 Maya](../.cache/xbot-dev-prod/shared-tool-output-bqgrwn74/textual-to-maya/store/sessions/01a21399-2698-721b-8d54-f8a9936ded93/threads/main/rollout.jsonl)

共享主线程的 `/tool-history` 可查看最近 50 项已结束的工具调用，包含正常回合。终端按记录显示退出状态，通过同一引用校验输出对象，再以最多 4 KiB 分页读取。实际 Textual 批准一条检查命令，写入工作区验收文件，命令以 0 退出并保存约 24 KiB 输出。Maya 重开同一会话，打开输出末页核对中文尾行，再批准两项本地检查，收到 7 和 0 两个退出码。Textual 接续后回查到了 Maya 的结果。核对了输出对象哈希、工作区文件及查询前后的日志字节，两端离线校验均通过。已存退出码由共同工具记录读取。历史工具缺失退出码时只显示当时保存的结果。 [共同会话](../.cache/xbot-dev-prod/tool-history-terminal-o3bk00lp/store/sessions/01a2145d-32c3-71c6-918d-21bd4b3021ef/threads/main/rollout.jsonl)

共享根启用 `file-change-references` 后，`/changes` 列出本会话最近 50 次有证据的原生工作区编辑。`/changes <execution-id> [offset]` 显示具体文件、编辑前后的 SHA-256 和分页差异，打开差异时校验内容对象。Maya 完成创建和修改后，Textual 展开并核对了历史差异。Textual 随后保留 CRLF 修改同一文件，用补丁删除另一文件，并在最终回复前中断。Maya 接手后读到了两项记录。之后人工改写当前文件，历史差异仍对应工具实际写入的字节。证据覆盖工作区内可读的原生 UTF-8 文件修改，shell 和路径管理工具的写入仍需要单独检查。 [双向交接原生日志](../.cache/xbot-dev-prod/shared-file-changes-iweej8rq/store/sessions/01a213a6-8c27-7401-b2bf-6dbe158eb9bc/threads/main/rollout.jsonl)

共享根启用 `job-history` 后，`/jobs history` 可查看 `main` 线程的排队、执行和确认终态，最近 50 个终态可按 ID 查阅。`/jobs history <id> [offset]` 校验并分页显示可用的 shell 输出。实际终端中，Textual 读到了 Maya 失败作业的退出码 7、54,036 字节的输出尾部及已取消作业。Maya 读回 Textual 成功作业的输出，并将进程中断前仍在运行的作业标为结果未知。原工作区标记只写入一次。旧共享根可用 `session upgrade` 启用，原日志继续保留。进程接管与历史作业的续跑仍待完成。 [双向交接原生日志](../.cache/xbot-dev-prod/shared-job-history-mzvpqrcj/store/sessions/01a213bf-c32e-717f-b827-007ef1122d11/threads/main/rollout.jsonl)

Agent 可以在共享主线程按需发现 `job_history`，用作业 ID 和字节偏移查阅已保存的结果。由仅含共同日志与内容对象的副本接续，Textual 读到 Maya 的退出码 7 和长输出尾页，Maya 读到 Textual 的退出码 0 和输出。两端都通过工具看到中断作业的结果未知及工作区核查提示。Textual 在模型请求挂起时仍可用 `/jobs history` 打开输出。验收逐条核对了此前作业事实、对象哈希与工作区文件。两端离线校验均确认 67 条记录和 11 个内容对象。 [共同原生会话](../.cache/xbot-dev-prod/model-job-review-9_09xp98/store/sessions/01a213bf-c32e-717f-b827-007ef1122d11/threads/main/rollout.jsonl)

共享根启用 `interaction-history` 后，`/recover-interactions` 可查看 `main` 线程里尚在等待的请求和最近 50 项结果。请求在展示前落盘，客户端答复在唤醒等待者前保存。共享记录保留交互身份、工具名称、结果和授权档位，工具参数及回答正文由各端原有机制处理。现场在 Maya 批准一次 shell 并回答问题，Textual 读回两条结果后拒绝另一次 shell，再在新审批仍等待时终止进程。Maya 重开提示一项交互已关闭，并读回拒绝和中断状态。随后发起了新的审批，用 Esc 取消，日志保留了独立的取消状态。工作区只有当初批准的命令写入的文件。历史记录本身不授予权限，重开后需要当前运行时重新批准新的调用。旧共享根可用 `session upgrade` 启用，保留原日志。 [双向交接原生日志](../.cache/xbot-dev-prod/shared-interaction-history-997a_xxy/store/sessions/01a213d0-8463-7ce4-a2fd-9b91ceb554d2/threads/main/rollout.jsonl)

共享根启用 `goal-checkpoint` 后，同一个 `main` 线程可以在两端接续目标，包括身份、修订、阶段、进度、下一步和累计计数。实际在 Textual 写入发布草稿后用尽首轮额度，Maya 接手时显示 `1/1` 并拒绝直接续跑。用户提高上限后，Maya 从已有进度生成审阅文件。Textual 再接手时显示 `2/2`，经授权继续并产出验证文件，原目标以三轮结束。两次续跑的模型请求都携带了交接的下一步。另一个 Maya 目标在首次模型请求期间进程中断，Textual 保留已开始的一轮并等待明确恢复。清除目标也会写入共同日志。 [双向接力和中断原生日志](../.cache/xbot-dev-prod/shared-goal-ozk5pj4h/store/sessions/01a213db-f15c-7eae-a74b-461c34db8b79/threads/main/rollout.jsonl)

两端的目标调度已接入 Agent 单轮执行上限。真实终端中，Textual 核对工作区草稿并保存检查点，达到工具调用上限后暂停。Maya 打开同一会话，显示暂停原因和恢复命令，收到 `/goal resume` 后使用已有下一步检查第二份文件。达到模型步骤上限后再次暂停。Textual 重开后读到同一目标的第二个检查点。两个回合各自保存了进度答复，只有用户明确恢复才开始下一轮，两端离线校验通过。 [共享会话](../.cache/xbot-dev-prod/goal-agent-limits-b63wpf95/store/sessions/01a2151f-9892-7c06-a032-3a8d2f5adcb5/threads/main/rollout.jsonl)

目标拥有的回合发生执行错误时，Textual 现在会保存阻塞阶段、错误类别、检查点和下一步。实际用本地供应商在写入发布草稿后返回 HTTP 401。Maya 重开同一会话，显示阻塞原因，并通过 `/recover-tools` 和 `/changes` 检查已保存的写入。用户恢复目标后，Agent 按需发现 `recover_tools`，核对历史结果及现有文件，然后完成目标。共享日志只记录一次文件写入，文件修改时间也与首次写入一致。Textual 重开后读到目标完成。两端离线校验通过。 [共享会话](../.cache/xbot-dev-prod/goal-failure-resume-kx46tndr/store/sessions/01a21525-6d86-7154-baab-2a0bb2dd542a/threads/main/rollout.jsonl)

共同 Agent 的整文件写入和精确替换可使用同一套 `edit` 参数。真实终端中，Textual 切换供应商后保留了 Agent 选择的 `edit` 和 `read`，创建带中文及 CRLF 的发布文件。Maya 接续后，旧 `write` 规则要求审批，确认后才覆盖正文，再做精确替换。Textual 重开并通过 `/changes` 读回差异，两端离线校验通过。[共享会话](../.cache/xbot-dev-prod/common-edit-write-y8wqohe0/store/sessions/01a2152d-d50e-72fe-b695-f5e76bde9f34/threads/main/rollout.jsonl)

两端本地线程会记住 `read` 看到的文本内容。实际在 Textual 和 Maya 各自完成读取后，从终端外改动状态行，再让 Agent 分别尝试整文件覆盖和精确替换。两次都返回 `content_changed`，没有生成文件变更记录。重新读取显示新内容，随后只修改标题，保留人工修改、中文及 CRLF。两端离线校验通过，成功记录中的前置哈希对应人工修改后的字节。观测保存在活动线程内，重开后需要重新读取。 [共享会话](../.cache/xbot-dev-prod/edit-file-observation-k777k6r_/store/sessions/01a21537-59b4-71c1-b784-a9c1ae4f125d/threads/main/rollout.jsonl)

两端的 `edit` 都接受 `mode: patch` 和单文件统一差异。真实终端中，Textual 应用含两个补丁块的改动，Maya 接力时拒绝了第二块不匹配的版本，文件保持原字节。Maya 随后更正并应用补丁，获批后删除一个无末尾换行的文件。Textual 重开读到了删除差异，两端共享日志离线校验通过。C++ 测试也覆盖了补丁创建。[共享会话](../.cache/xbot-dev-prod/portable-file-patch-vyccigw4/store/sessions/01a2153d-222d-7eab-b53a-e8f72efe5029/threads/main/rollout.jsonl)

补丁模式现已统一按声明行号和原始字节校验，Textual 直接解析单文件统一差异。真实终端中，两端分别拒绝了旧文本存在于别处的偏移补丁，修正行号后才写入。共同日志中两次失败均无文件变更，成功记录的前后哈希与实际字节一致，人工插入的中文行和 CRLF 完整保留。两端离线校验通过。 [共享会话](../.cache/xbot-dev-prod/exact-patch-alignment-j9ljds51/store/sessions/01a21542-3927-76c2-aeef-c14c33e8efb2/threads/main/rollout.jsonl)

旧共享根可以执行 `xbot session upgrade --data-dir PATH`。各用原运行时重开一个此前原生保存的暂停目标，将它接入共同日志，再由另一端读取原目标、暂停原因和 `0/3` 额度。升级命令保持原日志字节不变，第一次读取目标时才追加记录。 [Maya 旧目标](../.cache/xbot-dev-prod/legacy-goal-adoption-pqiz95kn/maya/store/sessions/01a213de-cdbf-764d-92cd-539332ac94d6/threads/main/rollout.jsonl) · [Textual 旧目标](../.cache/xbot-dev-prod/legacy-goal-adoption-pqiz95kn/textual/store/sessions/01a213de-ecdc-7563-b9d4-64aa6730fdd2/threads/main/rollout.jsonl)

升级前可用 `xbot session backup DEST --data-dir SOURCE` 制作可直接续聊的旧格式副本。两端从同一个旧根保存副本，校验日志及内容对象后一次发布，并核对了配置和原生数据的字节。实际升级源根后，用对端分别从两份副本接续原会话。活动写锁、已存在的目标和损坏对象都会拒绝发布。 [Python 备份清单](<../.cache/xbot-dev-prod/shared-backup-akdv5d8i/Python 快照/store.json>) · [用法](README.md)

两端新增 `xbot session verify --data-dir PATH`，可用 `--session ID` 指定会话。命令只读检查共享日志的完整记录、事件身份、工作集格式及引用对象的大小和 SHA-256，汇总待恢复操作。使用实际文件编辑会话验证了 17 条记录和 8 个对象。无锁文件的备份副本得到相同结果。不同内容的同尺寸对象、截断尾部和活动写锁分别返回错误，两端均未改写源字节。另在旧版纯文本副本上，由 C++ 修复截断尾部并续聊，Python 接续后再次通过两端检查，原始数据保持原样。离线检查覆盖当前及早期共享根。 [已检查备份](../.cache/xbot-dev-prod/shared-verify-backup-1uxauzo7/store/store.json) · [旧格式续写](../.cache/xbot-dev-prod/shared-verify-backup-1uxauzo7/legacy/sessions/b4dc96f2429c467c862a93a5ea19a350/threads/main/rollout.jsonl)

两端已提供原生数据根的 `session migrate plan`、`apply` 和 `verify`。在关闭源运行时后，用对应版本读取本地快照，校验后将目标目录一次发布。第一主线程沿用原会话 ID，额外主线程分成独立会话，子线程和插件私有数据保存在 `migration/native`，清单列出映射及原文件校验和。实际从 Python 和 C++ 原生文件分别迁出一份会话，保持工作集内模型观察及 50,163 字节的工具产物，由对端重新校验并续聊。两份源树均与迁移前逐文件哈希一致，已有目标受到保护。同尺寸的备份文件损坏也会被识别。回滚时用原 Runtime 打开原根。共享日志当前承载主线程工作集，原生审批、队列、后台作业和子线程仍可在备份中查阅。 [Python 迁移清单](../.cache/xbot-dev-prod/native-migration-terminal-losp2nhl/python/migration/report.json) · [C++ 迁移清单](../.cache/xbot-dev-prod/native-migration-terminal-losp2nhl/cpp/migration/report.json)

共享主线程启用 `thread-selection` 后，模型、推理档位和 Agent 的选择在提交设置时写入共同日志，显式选择的工作区也随之保存。修改选择会使另一端的旧投影失效，重开时从共同选择和历史重建。实际从 Maya 启动并选定工作区 Agent，由 Textual 更换 Agent、模型和推理档位，再交给 Maya 调整模型与档位。两次交接期间没有新回合，随后 Textual 的本地 mock 回合使用移交后的模型与档位。另新建了一份会话，在零回合时退出 Maya，Textual 从另一启动目录按原 ID 恢复同一工作区、Agent、模型和档位。两端都通过该日志检查。早期共享根可用 `session upgrade` 启用，接手端从自己的配置解析同名模型和 Agent。 [双向交接](../.cache/xbot-dev-prod/shared-selection-terminal-hyv1yvoc/store/sessions/01a21434-a2a2-76fa-840e-a2d485192499/threads/main/rollout.jsonl) · [首聊前恢复](../.cache/xbot-dev-prod/shared-selection-terminal-hyv1yvoc/store/sessions/01a21439-652a-7db6-9c72-a771f45b5181/threads/main/rollout.jsonl)

本地 TUI 可以在同一个终端内用 `/session` 或会话选择器切换，也可用 `/new` 在当前工作区新建。真实终端核对了目标会话有活动写锁时保留当前会话、按标题查找、返回后继续编辑未发送草稿，以及新会话在原工作区独立写入首次提交。两端离线检查均通过。草稿随终端进程保留。每次切换会关闭旧会话的本地运行时并获取目标写锁；当前有回合、排队输入、审批或后台任务时先等待或中断。 [Textual 新会话](../.cache/xbot-dev-prod/shared-navigation-terminal-iukq8iuy/store/sessions/3b2ec60d34de4111abbf2f246cd4b226/threads/main/rollout.jsonl) · [Maya 新会话](../.cache/xbot-dev-prod/shared-navigation-terminal-iukq8iuy/store/sessions/01a2144d-f04b-7a1a-8cd5-5db587a14f39/threads/main/rollout.jsonl)

共享本地会话选择器按主日志最近写入排序，仍标明当前会话。两端可用标题、会话 ID 和工作区组合查找。实际由 Python 创建较早会话，C++ 给两个会话写入后续回合。两套终端都把刚继续过的较早会话排在首位，通过中文路径和 ID 筛选并打开正确目录，切回后保留了未发送的草稿。两端校验通过，共覆盖 2 个会话和 11 条记录。 [最近续写的会话](../.cache/xbot-dev-prod/recent-session-picker-63ss028z/store/sessions/a-release/threads/main/rollout.jsonl) · [返回的会话](../.cache/xbot-dev-prod/recent-session-picker-63ss028z/store/sessions/z-handoff/threads/main/rollout.jsonl)

共享本地终端可用 `/new [workspace]` 明确选择目录。支持带引号的相对路径，新会话在首条输入前就保存所选工作区。实测 Textual 从初始目录进入带中文和空格的目录，Maya 重开后从那里新建第三个目录的会话，接着由 Textual 切换并读回。两端的实际文件工具分别读到目标目录的同名文件，模型选择也来自目标目录的 YAML。无效路径在原终端显示警告，两端离线校验通过，初始会话日志字节一致。 [Textual 新工作区](../.cache/xbot-dev-prod/workspace-choose-terminal-pjudwnxp/store/sessions/c0a04887f72d40638bae1552bde57ef4/threads/main/rollout.jsonl) · [Maya 新工作区](../.cache/xbot-dev-prod/workspace-choose-terminal-pjudwnxp/store/sessions/01a2146e-6a2b-7070-a391-2b63a8eef133/threads/main/rollout.jsonl)

原生本地终端也支持 `/new [workspace]`。两端以真实终端在含中文和空格的目录新建任务，加载该目录的模型配置，实际读取本目录的同名文件。返回初始会话后，在会话选择器里各往返一次，原草稿留在所属会话。新开会话时可以指定目录。原生终端切换已保存会话时，由服务端读取目标工作区。 [Textual 原会话](../.cache/xbot-dev-prod/native-workspace-terminal-yhdhhd6o/Textual/sessions/20261126-045828-a039/threads/main/rollout.jsonl) · [Textual 新工作区](../.cache/xbot-dev-prod/native-workspace-terminal-yhdhhd6o/Textual/sessions/20261126-045833-a7f0/threads/main/rollout.jsonl) · [Textual 连接](XBotv2/tui/impl/transport.py)

原生 `tui --session` 与 `once --session` 启动时先读取已保存的工作区，再加载配置。实际从含损坏插件 YAML 的无关目录启动，两个入口均选用原工作区的模型，并通过文件工具读取了该目录的文件。显式传入冲突的 `--workspace` 时返回退出码 2。 [原生会话](../.cache/xbot-dev-prod/native-workspace-terminal-yhdhhd6o/Textual/sessions/20261126-045828-a039/threads/main/rollout.jsonl) · [启动入口](XBotv2/main.py)

常规 `once` 也实测完成了一个写入文件、退出码为 7 的工具调用，命令退出码保存在共享日志，最终回复按脚本入口输出。 [本端 once 会话](../.cache/xbot-dev-prod/shared-tool-checkpoints-5uan0ntd/textual-once/store/sessions/cc1175c40151464894c4262585d7ee19/threads/main/rollout.jsonl)

已有共享根可启用 `history-edits`。实测用 C++ 导入 Python 工作集，Textual 追加再撤销一轮，Maya 读回原消息并清空历史，随后 Python 从空历史继续同一身份。反向由 Python 导入 C++ 工作集并由 C++ 续写，源工作集的文件哈希保持。历史编辑以 `history.replaced` 留在同一日志。 [第一次导入与编辑](../.cache/xbot-dev-prod/shared-history-edits-_crox9m8/store/sessions/01a21227-3104-7616-b7e3-1b9fc93cedce/threads/main/rollout.jsonl) · [反向导入](../.cache/xbot-dev-prod/shared-history-edits-_crox9m8/store/sessions/90be1f56b44149f0a9eba7dcf8b8d888/threads/main/rollout.jsonl)

两个独立 HTTP 服务已协商 `xbot.v4`。同一客户端从两端发现 `configuration.list/read/validate/apply`，实际交替修改了同一份全局插件 YAML，核对原文、revision、无副作用校验及过期草稿冲突。操作按各自进程已挂载的插件公布。 [HTTP 合同](XBotv2/docs/http-api.md)

同一 HTTP 客户端分别在两个服务打开、检查、激活及恢复各自的作用域。以不同的会话身份定位同一个工作区，Python 保存工作区插件 YAML 后 C++ 读回相同字节与 revision。 [作用域操作](XBotv2/session/impl/http.py)

两端均可通过 `agent.input.submit/inspect/wait` 提交对话、查看队列并取回结果。用同一个客户端重开两个独立进程，分别读回原生持久化答复，再完成一条新输入。重试原 ID 复用已存结果，正文变化返回冲突。同一 HTTP 客户端也验证了 `agent.input.update/cancel/interrupt`。编辑待处理的正文和投递目标后，取消保留修订后的正文。运行中的取消和中断都能通过原 ID 等到持久终态。 [输入操作](XBotv2/docs/http-api.md#messages-history-queue-and-stream) · [Python 会话](../.cache/xbot-dev-prod/common-input-control-c12sziq2/python/sessions/input-control/threads/main/rollout.jsonl) · [C++ 会话](../.cache/xbot-dev-prod/common-input-control-c12sziq2/cpp/sessions/input-control/threads/main/rollout.jsonl)

两端 `serve` 可接入共同数据根中选定的 `main` 线程。用真实本机 HTTP 客户端由 Python 接收输入，C++ 继承工作区并读取文件，Python 再打开时读到了工具结果。随后双方均用原输入 ID 获取另一 Runtime 的答复，重试检查保持日志字节一致。回执由共同日志重建，查找只保留记录位置。 [共同原生轨迹](../.cache/xbot-dev-prod/shared-headless-53yjksz5/store/sessions/b57b87686c094c46b9be149ac1024eef/threads/main/rollout.jsonl)

从公共配置 API 保存了一个 `llm` provider 和 model。两边各自新建作用域，均从同一份 YAML 选择 `release-preview` 并返回配好的本地 mock 答复。共同 SSE 客户端在两个独立作用域读取 `turn/start` 和 `turn/end`，用 `Last-Event-ID` 取回后续事件，游标超出保留窗口时收到可恢复冲突。同一个客户端也在供应商结束前收到 `assistant.delta` 与 `assistant.reasoning`。断开后续读中文和 emoji 所在回复，核对了消息 ID 及 UTF-8 字节偏移。审批、作业和其他插件事件仍有各自的原生合同。 [配置源文件](../.cache/xbot-dev-prod/shared-headless-53yjksz5/store/config/plugins.yaml) · [HTTP/SSE 合同](XBotv2/docs/http-api.md#messages-history-queue-and-stream) · [流式答复](../.cache/xbot-dev-prod/common-output-stream-o06bpc51/python/sessions/input-control/threads/main/rollout.jsonl)

共同客户端从两端发现 `/goal`，用 `command.execute_raw` 查询当前目标。Python 复用线程命令注册及执行路径，忙碌时仍可查状态。两端接受带前导空白和 Tab 的命令，未知名称返回可展示的命令错误，空命令返回 HTTP 400。这条查询未创建模型回合，共同会话日志保持原字节。 [命令合同](XBotv2/docs/http-api.md#commands-and-tools)

Textual 重开此前超时的 Go 会话时显示中断输入数量。共享日志用原输入身份保存中断结果，未再次提交该输入。脚本入口也在标准错误显示恢复信息。 [中断会话](../.cache/xbot-dev-prod/go-product-task-k6m1m1tv/store/sessions/271b8889061c45b394ede886901ed7ef/threads/main/rollout.jsonl)

Python 模型可用 `discover_tools` 按需加载浏览器、子 Agent、技能和 MCP 工具的 schema。默认保留文件、shell、搜索、网页读取和目标控制。Agent 明确指定工具名单且未提供发现入口时，按该名单呈现。真实 Go 模型通过发现工具盘点页面操作并交付检查清单。早期版本重跑浏览器发现流程时，首轮提供 24 个工具，发现后只增加 8 个交互式浏览器工具。工具执行继续通过原有权限层。 [工具发现实现](XBotv2/agentloop/impl/tool_presentation.py) · [Go 原生会话](../.cache/xbot-dev-prod/go-product-task-k6m1m1tv/store/sessions/5f89026f29b846f9b69f0ba9482b8cbd/threads/main/rollout.jsonl)

后续将任务板、主动申请权限与沙箱资源、旧历史、标题和手动压缩移入按需目录。默认从 27 降到 17 个工具。相同配置下，仅工具 schema 的估算从 7,943 降到 5,389 tokens。实际用 Go 的 DeepSeek V4.1 Flash 走完文件检查与任务板流程，模型按需加载四个任务板操作，保存两项完成记录和两份文件的核对结果，源文件字节保持一致。本次记录了十次模型请求，其中四次调用发现入口。现场还记录了一次以文本模式读取目录的失败，最终保存了两份目标文件的核对结果。 [Textual 原生会话](../.cache/xbot-dev-prod/go-planning-textual-xlxr6yrb/data/sessions/20261126-054410-6785/threads/main/rollout.jsonl)

默认 `read(path)` 已对齐目录读取。文本文件按原有偏移和返回上限读取，目录直接返回有界条目列表，仍可显式选择 `utf8` 与 `list`。实际 Textual 终端通过 `read(path=".")` 一次取得目标文件名。沙箱下也核对了隐藏条目过滤和返回上限。 [Textual 原生会话](../.cache/xbot-dev-prod/directory-read-terminal-kp6b8vv6/Textual/sessions/20261126-055443-85e2/threads/main/rollout.jsonl)

工具发现可在一次 `query` 中按完整名称选择最多三项，支持空格和逗号。用同一份文件核对任务重跑 Go 的 DeepSeek V4.1 Flash。模型首次请求四项，收到上限提示后一次选定 `task_create`、`task_update` 和 `task_list`。这次工具发现从四次降到三次，模型请求从十次降到九次。原生记录核对了两项任务完成和两份文件结果，源文件字节一致。 [Textual 原生会话](../.cache/xbot-dev-prod/go-planning-textual-midss2tj/data/sessions/20261126-060219-9ab7/threads/main/rollout.jsonl)

发现工具可跨组按名称或任务搜索，精确名称只加载一个 schema，描述搜索最多加载三个并列最匹配项。较大分组先列工具名，新增 schema 追加到请求末尾。真实 Go 发布审阅从 24 个工具增加至 25 个，发现技能并完成本地清单读取。后续模型请求未在本次 220 秒运行期限内返回，技能执行与最终答复尚未完成。 [本次原生会话](../.cache/xbot-dev-prod/go-ranked-tool-discovery-so3lyly6/data/sessions/20261125-184521-715b/threads/main/rollout.jsonl)

## 1. 基线发布判断

审计基线已能完成真实模型对话，当时仍缺干净环境安装、单供应商首启、可安装插件 SDK、完整配置提交和跨实现续聊。上方 `dev-prod` 记录跟踪这些事项的实现与验收。发布目标为 Linux 本地单用户运行时，支持 CLI、TUI、HTTP/SSE 和 ACP。Web、浏览器、MCP 等按发行包声明可用能力及系统前置。 [README](README.md) · [开发文档](XBotv2/docs/development.md) · [HTTP API](XBotv2/docs/http-api.md)

| 现场检查 | 审计基线结果 |
| --- | --- |
| 当前源码入口 | `python -m XBotv2.main --help` 正常。原 `.venv/bin/xbot` 仍指向旧 `xbotv2.__main__`，出现 `ModuleNotFoundError`。 |
| 从当前提交出包 | 产出 `xbotv2` 和自研 `xcore` 两个 wheel。在隔离环境安装两份 wheel，复用现有第三方依赖后，`xbot --version` 为 `0.2.0`。这一过程验证了入口及项目资源，独立依赖解析仍需正式发布 CI。 |
| 首启和错误传播 | 未配置被动供应商凭据时，默认树解析先报缺失 `DEEPSEEK_API_KEY`，连显式选择其他供应商的启动也受影响。一次真实请求错误写出了 `Error` 但 `xbot once` 返回 0。 |
| Mock 与真实 Go 对话 | 安装后的 `xbot once` 完成 mock 对话。真实 Go 请求在本地 10808 代理上返回 `XBOT_PY_LIVE_OK 6`，进程退出 0，rollout 落盘状态为 `completed`。运行日志显示 `deepseek-v4.1-flash`、`context_window=1000000`，并收到了推理、正文与用量。这一轮未做极限上下文压测。 |
| Web 发布资产 | 基于源码提交直接构建的 wheel 无 `web_dist`。覆盖可写数据目录后，安装入口明确报错要求构建或安装 Web 资产。 |
| 架构检查 | `scripts/check_architecture.py` 通过。它检查架构导入边界，发布门禁还需安装、静态类型、运行和互操作验收。 |

证据对应 [发布元数据](pyproject.toml)、[默认树](XBotv2/xcore.yaml)、[虚拟环境与包安装验证](XBotv2/docs/development.md)、[CLI](XBotv2/main.py) 及 [供应商契约](XBotv2/llm/api/contracts.py)。

## 2. 对齐用户旅程和公开协议

### 2.1 先把一段真实工作做成完整体验

首发以「在本地工作区交付一个可检查的结果」为主旅程。启动后，用户能看到工作区、Agent、模型、隔离策略和续聊入口，随后可以用普通语言工作，也可以用命令切换模式和操作会话。完成时能看到变更、验证结论和未处理事项，并可以回到同一会话继续。通用产品门槛在于交互连续、可接管、可追责。团队协作和插件数量排在这些门槛之后。

| 用户时刻 | 现状与设计决定 |
| --- | --- |
| 第一次打开 | 默认树会为未选用的供应商解析凭据，安装路径也受 wheel 资源和工作区依赖影响。首次向导只询问一个工作区、一个供应商和权限级别，可用 mock 体验。会话条固定显示当前模型和授权范围。高级设置可以随后改动。 |
| 输入、跟进、打断 | Python Ctrl+P 打开命令面板，Ctrl+Q 编辑队列，Esc 中断，F2 设置。C++ Ctrl+P 打开会话，Ctrl+G 打开队列，Esc 兼作关闭菜单，Ctrl+Enter 发送 steer。同一按键在两端造成不同结果。确定共同动作及帮助文案，按焦点解释 Esc，保留输入草稿。发送前明确“当前步后追加”或“下轮排队”，确认接纳才清空草稿。 |
| 等待和接管 | 待批准、执行测试、等模型、后台任务和重连需要不同状态，交互不能靠一条流式状态栏解释。主界面显示当前步骤、作用域、最近可见进展及有效操作。批准卡片显示命令或文件、范围、影响和批准有效期。取消时展示哪些工作已经发生、可能仍在执行，以及如何检查。 |
| 审查结果 | 真实任务已完成读、改和重跑测试，最终摘要由模型给出。产品还需要由执行事实派生的变更列表、差异、进程退出码及验证结果，用户可直接打开。历史回看维持滚动位置，展开长输出按页加载。撤销、重生成和删除明确显示作用范围。 |
| 回到任务 | 实测安装后 `once --session` 能重新打开会话，接着因固定 `once` 输入 ID 抛出冲突。为新提交生成独立 ID，仅同一次重试重用。界面标出时间点、最后任务、待处理审批和恢复状态。可在支持的另一个实现打开同一会话并继续。 |

人机界面的固定入口是会话、命令、设置、停止、返回实时位置。TUI 初始视图仅显示工作区和输入区，权限、工具轨迹和使用量按需展开。审批弹窗或断线期间保持草稿、选区和历史锚点。无色终端、窄宽终端、中文宽字符、多行粘贴、屏幕缩放和纯键盘导航作为首发界面要求。交互由载体呈现，允许的动作和结果含义由 owner 提供。 [Python 按键和面板](XBotv2/tui/impl/app.py) · [C++ 帮助和快捷键](../xbot_cpp/xbot/tui/src/commands.cpp) · [CLI 输入入口](XBotv2/main.py)

本地 mock 的 Textual 终端走查中，`/help` 能列出 Agent、供应商、模型、任务和目标命令。输入草稿后按 F2 能打开设置，页面显示资源列表、编辑区和保存操作，按 Esc 返回后聊天草稿仍在。这条流程可以作为设置改造的交互基线，保存、冲突处理和热更新需要用下一次真实读写闭合。 [设置视图](XBotv2/tui/impl/view/settings.py)

### 2.2 Agent 如何使用提示词和工具

用同一缺陷任务、同一模型实测。两端各跑完读取两个文件、执行失败测试、编辑、测试通过，并在自己的最终输出使用各自工作区 `AGENTS.md` 的专有标记。Python 该轮发布 40 个工具，关键步骤只用了 `read`、`edit`、`shell`。最后一次请求日志估算输入 11,247 tokens。C++ 发布 18 个工具，也完成了同样的操作。数字反映各自能力配置和请求，衡量模型可见负载时用同一计数器拆分静态指令、工具 schema 和历史，并记录供应商实际用量及缓存命中。 [Python 会话数据](../.cache/xbot-product-check/python-tools/data/sessions/20261125-004331-a683/threads/main/rollout.jsonl) · [C++ 会话数据](../.cache/xbot-product-check/cpp-tools/data/sessions/01a20e72-df8a-77d6-8e72-597df2cbc51a/threads/agent/rollout.jsonl)

| 组件 | 保留与改造 |
| --- | --- |
| 默认工具 | 保留读文件与目录、搜索、受保护编辑和运行命令，用于基础开发。Python 的 `path` 聚合目录、文件与属性操作，`edit` 可写、替换和 patch。明确只读发现由 `read/search` 承担，改动由 `edit` 声明作业类型、预期摘要和写入边界。创建与覆盖需要不同模式和权限说明。大型输出按统一 artifact 引用返回。 |
| 扩展工具 | 任务清单、团队、后台作业、浏览器、MCP 只有相应能力启用且用户或 Agent 选择时才入本轮目录。一次选择在工作流内稳定，下一轮记录目录变化。工具卡附 owner、权限、可用性和错误恢复提示。用运行中的同一能力目录生成 schema、帮助和权限预览。 |
| 人类命令 | `/help` 的内容来自命令定义，列出作用域、例子和副作用。客户端命令操作 UI，服务端命令调用有归属的业务操作，模型工具维持自己的接口。未知命令给出建议并恢复草稿。`shell` 的进程退出非零、工具调用失败、拒绝和取消各有结果。 |
| 提示词 | Python 已有工作目标、失败恢复、权限及证据规则，C++ 默认角色指令更简短。保留清晰的工作目标、可执行策略摘要、工作区规则、工具目录和历史。每个组件注明来源、作用域、优先级、版本和费用。将相同的工具定义及厂商行为移出角色提示。 |
| 上下文 | 运行时策略由工具网关强制执行。仓内指令限定在可信工作区与路径范围，标记来源，文件正文和工具结果以数据角色加入。先保留活跃用户目标、当前步骤、授权状态和最近证据；低价值大输出按需读引用。压缩时保留未决事项、可追溯证据和重新获取入口。 |

提示词发布可查看“本轮上下文组成”摘要，包括来源、裁剪、工具数和估算大小，用户看到的说明与模型实际请求共享编译结果。保活同一会话中的 stable prefix，按实际内容与供应商计量采集使用量。通过几个有代表性的工作任务观察是否选对工具、遵从仓库规则、修正失败、处理用户中途改意并交出可检查的结果，再决定删减哪些套话和默认工具。 [上下文构建](XBotv2/context_builder/impl/builder.py) · [Python 文件工具](XBotv2/coretools/impl/filesystem.py) · [C++ 文件工具](../xbot_cpp/xbot/coretools/src/file_tools.cpp)

### 2.3 自主运行、渐进披露和缓存

模型启动时提交当前 Agent 经常调用且已授权呈现的工具。可选工具先登记名称、用途及可搜索描述，发现时按任务命中加载少量最相关的完整 schema，并在当前工作阶段维持顺序。只有任务确实需要一组能力时才展开整组。Python 和 C++ 各自用真实任务选择默认工具。提交给模型的 schema 数与实际 token 一起衡量，发现动作与工具调用继续各自遵守能力和权限规则。 [Anthropic Tool Search](https://platform.claude.com/docs/en/agents-and-tools/tool-use/tool-search-tool) · [OpenAI Tool Search](https://developers.openai.com/api/docs/guides/tools-tool-search)

普通对话允许 Agent 在当前任务和授权内连续执行多个步骤。跨回合的自动继续由用户显式启动，界面始终可见，独立于聊天窗口的连接状态。两端按线程持久化目标并支持后台任务结束后唤醒。重开会话时暂停自动续跑，等待用户明确恢复。启用 `goal-checkpoint` 的共同数据根已经能交换目标检查点与累计计数。跨端恢复仍需覆盖挂起的作业、审批与预算来源。 [Python goal](XBotv2/goal/impl/plugin.py) · [C++ goal](../xbot_cpp/xbot/goal/README.md)

| 能力 | 最终行为 |
| --- | --- |
| 授权内自主推进 | 用户消息是工作目标。Agent 可调查、编辑、执行和验证；涉及高影响操作、扩大作用域或关键证据缺失时，交回明确问题。跨回合模式保存目标、用户认可的范围、可选预算、启动 generation 与最近进展。模型可提议下一步、完成或阻塞，由目标 owner 校验当前 revision、活动 I/O、授权和证据，然后变更状态。 |
| 推进和完成 | 每次续跑把可核验的结果或新事实附到检查点，说明下一步与剩余工作；输出模型摘要的动作只更新可见说明。有重复失败时诊断原因并改用仍获授权的路径。既有作业仍在运行时订阅其完成事件。检查点中的阻塞理由、证据和待处理决定可从状态面板查看。目标完成前确认外部作业终态、需要的产物及验证结果。 |
| 暂停与恢复 | 暂停让 scheduler 停发新步骤，并标明仍在排空的操作；取消对活跃模型、工具和用户问题发出可追踪的中断。恢复前读已提交前缀、核对授权 revision 和外部副作用，再让用户选择继续、收尾或保留会话。只有对应策略允许且副作用具备幂等标识的步骤才可自动恢复。跨客户端重复点击批准或继续由幂等 ID 收敛到同一结果。 |
| 界面三层披露 | 主视图展示目标、当前步骤、最近进展、是否需人工、暂停与停止。展开步骤能看工具、权限、命令和变更；审计视图再打开完整历史、使用量、配置来源和 artifact。切换视图不改变草稿、滚动位置或授权。工具繁忙时可继续编辑和缓冲下一条指令。 |
| 上下文三层披露 | 首轮提供少而清楚的基础工具与职责，扩展能力目录用短名称、用途和权限摘要展示。选用某类能力后，一次性装载其可调用 schema 和必要指令，并在其工作阶段保持稳定。继续使用工具读取文件、长输出与历史窗口中所需的细节。降级时说明能力缺失及仍可执行的动作。 |

前缀由通用规则、模型映射规则、Agent 角色、选定能力 schema 和作用域稳定规则按确定顺序组成。同一会话、同一模型与授权 revision 下保持工具名、顺序、JSON schema、消息边界及会话路由头稳定。时钟、待办动态、当前步骤和历史摘要放在可变后缀。工具、工作区规则或权限真正变化时，在安全边界产生新的上下文 revision 并提示变更来源；跨工作区和授权域隔离缓存。压缩只改变请求工作集，保留原始事实、摘要来源、引用和可恢复的未决事项。模型的原生上下文仍由适配器按实际限制使用，预算不足时明确裁剪位置。

实测 Python 首轮 `8,284` 个未命中输入 tokens，第二次请求 `8,192` 个 cache-read 和 `281` 个未命中输入 tokens；同一任务最后一次请求估算 `11,247` tokens。这证明该次工作中的前缀复用值得保留。发布指标用相同任务记录完整输入、命中、输出、辅助调用、端到端耗时、任务完成和现场人工干预。涨出的 cache hit 只有在总成本和结果质量一起核对后才有意义。 [实测计量](../.cache/xbot-product-check/python-tools/data/logs/xbotv2.log) · [OpenAI 计量映射](XBotv2/llm/impl/openai.py)

### 2.4 公共操作和发布合同

以独立于语言的操作、事件和轨迹作为共同验收。`POST /hello` 协商 `xbot.v4` 并返回实现和作用域，`GET /operations` 发布已挂载的操作，`POST /operations` 按名称向对应 owner 转发请求。共同的作用域、能力版本、输入幂等、历史游标及事件语义继续通过两端客户端验收。Python 已有的 `xbotv2.v3` 资源路由仍服务原客户端。 [Python 版本](XBotv2/protocol/api/version.py) · [HTTP API](XBotv2/docs/http-api.md)

| 共同旅程 | 合同与验收 |
| --- | --- |
| 从零安装和首次输入 | `xbot`/`xbot tui`、`once`、`serve`、`acp` 暴露共同首启参数，外加明确的实现可选入口。用户能用 mock 或已配置的一家供应商完成首轮。`once` 成功、取消和失败的退出码分别固定，失败输出结构化诊断。 |
| 工作区、Agent 和模型切换 | 统一 workspace 和会话身份，Agent 来源的覆盖及信任边界，模型、effort 和输入模态按声明协商。重复切换不创建上下文副本。 |
| 多步对话、工具权限和交互 | 客户端提交具名 `session/thread/input_id`。单一工具网关完成参数校验、权限判定、审批和执行。审批后取消与并发决议由同一个 interaction ID 竞争。恢复时展示待处理或明确中断。 |
| 队列、steer、取消、撤销、重生成 | 定义队列插入时机，`steer` 只在下一安全步消费，区分取消待执行输入、打断当前轮、取消后台 job。重生成继承用户输入身份，使用新的运行身份。 |
| 流、重连、历史与压缩 | SSE 流发送规范事件 ID、scope、seq、event type。暂态 delta 与持久消息各用自己的游标。游标过期返回可重试错误，客户端先取一致历史切点与活态快照，再订阅。压缩只改变模型工作集，完整历史和计量继续可寻址。 |
| 长任务、子代理、团队和 TODO | owner 公布 queued/running/terminal、父子权限、取消返回和完成通知。中断后的副作用进入可见状态，重复完成不会再触发一个对话轮。发布矩阵区分默认能力、可选扩展和暂缓实现。 |
| 媒体、技能、MCP 和浏览器 | 按能力声明文本、图片、媒体附件和客户端约束。上传和工具输出绑定 artifact ID。MCP 和 browser 资源由插件在关闭时回收，缺运行时依赖给出安装指引。 |
| 配置、历史复制、重启续聊 | TUI 和 API 使用同一资源目录和保存事务。两端交替打开公共存储，以同一 session ID 读到历史、模型绑定、工作集、附件和用量，并能继续提交下一次输入。 |

线协议采用具名 `{operation, request, scope, request_id}`。声明包含版本、输入输出 schema、是否有副作用、授权要求、最大数据大小和稳定错误码。失败统一携带 `code / message / retryable / details / request_id`。重复提交相同身份和内容返回既有结果，内容冲突返回 `409`。ACP 独立遵循 ACP 能力协商和会话协议，然后映射到同一 owner，交叉测试官方初始化、取消和会话历史能力。 [ACP 初始化](https://agentclientprotocol.com/protocol/v1/initialization)

### 2.5 两端功能对齐的边界

| 功能 | 当前产品差距 | 对齐后的归属 |
| --- | --- | --- |
| 启动、选择模型和客户端 | Python 有 `web`，C++ 有 `repl`，两边都有 `once/tui/serve/acp`，参数、profile 与默认线程不同。 | 共享会话定位、退出语义、遥测和能力发现。Web 和 REPL 可以独立交付，能在共享操作上继续同一任务。 |
| 人工操作和长会话 | 两端都可用 F2 修改 YAML 和资源，用 F5 重载本地运行时。待处理作业、审批和更细的历史操作仍按各 runtime 能力提供。 | 编目定义用户动作、参数、作用域和副作用，两端设置访问同一套 canonical 资源。已接纳输入和运行状态可跨重启、跨客户端找回。 |
| 文件、工具与审批 | C++ 直接暴露 `read/write/edit`，Python 用 `read/edit/path/search` 编组。工具形态、文件冲突、任务通知和权限事件仍各自解释。 | 接口按同一文件/作业/审批能力定义可观察语义，模型 schema 从实际工具选择生成。共同承诺覆盖空目录、长输出、相对路径、文件已变化和明确授权撤回。 |
| Goal、队列与协作 | 原生目标都可持久化并自动续跑。共享目标支持交接检查点与回合预算。两端已有队列、子代理、团队与任务板的部分设施。 | 主任务具有可恢复的工作进度，支持监督、停止和现场接管。导入未知可选协作能力时保留并展示事实，写入依赖可用性。 |
| 扩展、媒体和远程连接 | Python 扩展走工作区模块与内置集成，C++ 原生插件有 ABI 要求。浏览器、远程插件、媒介的可用范围依配置和平台。 | 第三方扩展有安装来源、兼容性和生命周期。两边都能以进程插件协议消费适配的扩展；MCP、浏览器、各媒体分别公布运行要求及可诊断降级。 |
| 持久化与跨端继续 | 两边实际生成的 history codec 和 SQLite 布局不同。 | 共同事实流、结构化状态与 blob 引用。读端可以查看原始事实，即使某个能力暂不可执行。 |

公测以本地开发主旅程的连续体验为门槛。后续各期继续覆盖长任务、协作、外部工具、媒体与跨平台工作，而扩展数量本身不决定默认界面复杂度。每个发布物列出基础能力、可启用扩展及依赖的平台能力；界面据此显示入口和配置建议。

## 3. Python 包、插件 SDK 与安装

当前安装入口的元数据存在 `Requires-Dist: xcore`，`uv` workspace 能绑定同仓源码，独立 wheel 的包解析遵循发行名。XCore 是本项目自研代码并与宿主一同发布。将它打进应用 wheel 的内部命名空间，迁移应用内部导入，移除发行依赖里的 `xcore` 和对 workspace 路径的发行假设。源码仍可单独维护 XCore 的单元测试。插件示例和外部项目统一依赖公开 SDK。 [Python 应用元数据](pyproject.toml) · [自研 XCore 源码](XCore)

| 发行单元 | 依赖与所有权 |
| --- | --- |
| `xbotv2` 应用 wheel | 包含自研 XCore、运行时、CLI、内置配置和基础能力。提供只装应用也可启动的 mock。第三方依赖按 Python 元数据解析，支持干净安装、升级及卸载。 |
| `xbot-sdk` 公共 SDK wheel | 公布插件入口类型、服务/事件/操作契约、schema 工具、`py.typed`、测试 harness。可与应用共同发布并锁定公共 API 范围。 |
| 内置可选组件或官方插件 wheel | Textual、Web 资产、LLM vendor SDK、Playwright、搜索和 MCP 各由实际组件声明依赖。先拆最重的浏览器和 provider SDK，再依据导入边界拆其他组件。Web 产物必须嵌入发布轮子或由独立官方组件明确提供。 |
| 第三方与隔离插件 | 通过 `pip` 等标准工具安装插件 wheel，wheel 声明自己的 `Requires-Dist`、Python 版本和 SDK 范围。可信进程内插件共享依赖解析结果。版本冲突或权限隔离需求使用有独立虚拟环境的插件进程，经版本化 IPC 提供服务。 |

用 `[project.entry-points."xbot.plugins.v1"]` 注册带命名空间的插件 ID。`importlib.metadata` 从已安装发行包发现入口及构建时生成的 manifest，不先 import 第三方实现。安装、锁定、启用是分开的状态。安装由用户发起，在已选环境里运行 pip 或 uv。工作区 YAML 声明可启用的插件时仅引用已安装 ID。`doctor` 报缺包、SDK 不兼容、元数据冲突、工作区未授权或隔离后端缺失。离线配置列出发现的缺依赖并返回可执行的修复命令。 [PyPA 插件发现指南](https://packaging.python.org/en/latest/guides/creating-and-discovering-plugins/) · [现有 Loader](XBotv2/loader/impl/runtime.py)

禁用旧 Loader 对共享 `sys.path` 的增删和隐式模块扫描。唯一开发入口允许显式安装本地 wheel 或 editable 包，并保留来源和版本。发布门禁在仓外临时环境运行 `pip install`、`pip check` 和真实 shell PATH 命令，覆盖应用独立安装、可选 extras、带传递依赖的样例插件、依赖冲突、升级回滚。CI 负责产出可追溯的发布锁、SBOM、签名或校验和及清晰许可。

## 4. XCore 精简和插件生命周期

当前应用已引入 `ServiceKey[T]`、`EventKey[T]` 和 owner 的 `api/`，架构约束已有基础。同时，Loader 读取动态 `mount_*` 约定，`inject/provide/Config` 通过属性声明，`Context.__getattr__` 返回 `Any`。字符串服务与泛型键会合流，`EventKey` 采用对象身份，外部包重新加载后难以诊断同名键。XCore 的 scope、isolate、service、event、middleware、fiber cleanup 和业务状态服务叠在同一中心，高层很难判断当前依赖何时有效、由谁停用及失败如何恢复。 [XCore Context](XCore/xcore/context.py) · [Fiber](XCore/xcore/plugin.py) · [事件键](XCore/xcore/api/events.py) · [加载器](XBotv2/loader/impl/runtime.py)

| 职责 | 改造后的归属 |
| --- | --- |
| XCore | 一个依赖图、作用域注册表、键/事件派发及生命周期执行器。只管理依赖、资源所有者和停机；不拥有会话 DB、命令、模型或客户端行为。 |
| 应用宿主 | profile、安装态插件目录、作用域策略、配置合并、generation 切换和能力健康检查。进程、会话、线程构成唯一生命周期层级。 |
| Agent Loop | 一次模型请求、工具执行、继续或停止的循环；依赖显式的 ModelPort、ToolPort、HistoryPort、InputPort。历史决定工作集，Provider 决定厂商消息映射，工具网关执行授权。 |
| 业务 owner | `session` 管身份与操作编排；`agentloop` 管输入及执行事实；`llm` 管模型与适配；`permissions/sandbox` 管授权与隔离；`persistence` 管耐久和文件；`config` 管配置资源提交。 |
| 客户端与运行方式 | TUI、Web、ACP、CLI 由同一操作/事件编目连接 owner。客户端只持交互展示状态和草稿。 |

SDK 的 `PluginSpec[ConfigT, DependenciesT]` 声明唯一 ID、版本、scope facet、typed config model、必需/可选 capability、提供的 capability 和可编辑资源。将依赖绑定为具名只读依赖对象，插件可自动补全及静态检查。进程内调用同一份 public `Protocol`/数据模型，独立插件进程在 IPC 边界验证 schema。键采用命名空间和契约主版本。注册时拒绝同 ID 异型或同 scope 多个独占 provider，兼容替换通过明确选择。跨 owner 请求走具名操作，事件用于发布事实，明确带结果的策略 hook 单独声明类型、调用顺序、失败语义及所有者。

收敛从目前最容易出现双轨的三处开始。`XCore Context` 的动态属性只过渡现有调用，新的业务读写走 typed key 或显式注入；缺失时由宿主报作用域与依赖链。`Loader` 汇集元数据和 scope facet，生命周期执行器统一工厂调用、事件注册与关闭；业务插件只声明资源和生命周期钩子。`PromptsService` 现以 fiber 绑定组件并在结束时调用 builder 注销，保持登记、来源和 cleanup 的单一发布路径。任何缓存、队列和回调都能归到一个作用域和 generation。已注册路由、订阅、工具和后台作业不应各自重新定义 scope 有效性。 [Loader](XBotv2/loader/impl/runtime.py) · [提示组件所有权](XBotv2/prompts/impl/plugin.py)

发布生命周期的可见状态为 discovered → resolved → prepared → running/ready → stopping → drained → disposed。缺依赖显示 pending 及完整依赖链。验证 config 和 DAG 后准备资源，成功后原子发布能力。任一步失败撤回该插件的路由、监听器、工具、后台任务和租约。必需插件失败使当前作用域启动失败，可选插件以可查询 degraded 状态继续。查找和运行持 generation lease。停止先关闭接纳和取消，再 drain 已接纳 I/O，最后按逆依赖顺序释放。热更新准备新实例、验证 ready、切换路由并排空旧实例，部分需要重启的配置由 owner 声明。 [现有运行时所有权证据](XBotv2/docs/runtime-closure.md)

迁移从一个外部示例插件贯穿配置、命令、工具、作用域和取消。接着迁移 LLM/权限/工具网关、存储和服务端载体。清除各批已替换的字符串兼容、动态别名和隐式注入桥。静态门禁检查 API/SDK 强类型、可选依赖显式判空、依赖 API 不导入实现和跨进程 schema 可序列化；运行门禁覆盖 DAG 环、超时、启动回滚、旧 generation 停止和独立进程崩溃。

插件开发旅程的样板可选现有搜索能力。开发者只依赖公开 SDK，声明其包依赖、工具输入输出、本地读取授权、配置资源和返回的 artifact；宿主读元数据给出可安装和可启用状态，挂载后在权限预览、模型工具目录和审计看到同一个 capability ID。卸载后新请求立即不可用，正在读取的调用有确定终态。用这个样板检验边界是否能帮助真实开发者，再决定哪些通用 API 要固化。

## 5. 配置编辑与供应商接入

当前 Textual 已有 F2 通用资源面板，服务器可提供 YAML overlay、每插件 schema、权限/沙箱和 Agent 文档，保存带 revision。YAML 节点编辑改动相应原文片段，保存前可查找并查看差异。每插件的 schema 表单仍会重新序列化覆盖文件。两个宿主在同一文档锁内比较 revision 并发布，插件语义在挂载时解析。有效配置目录由已展开的配置构建。多资源事务和应用失败后继续使用上一可用设置仍需推进。 [配置资源](XBotv2/config/impl/resources.py) · [插件目录及保存](XBotv2/config/impl/plugin_catalog.py) · [TUI Settings](XBotv2/tui/impl/view/settings.py)

发布一个设置菜单，左侧为 scope、资源和插件树，右侧提供 schema 表单和对应的原始 YAML/Markdown。所有可配置项可操作，包括启用状态、列表增删及重排、继承和清除覆盖、provider/models、工具政策、Agent 文档和外部插件自有字段。详情显示值来源、缺失条件、可选能力、差异和应用时机。显示密钥引用及是否可解析，值由供应商选择后按需在服务端读取。表单遇到开放字段或复杂表达式可直接切换原文。原文、注释、未知扩展字段和引号语义可往返。

两端统一为 `configuration.list / read / validate / apply`。`read` 返回资源 ID、格式、源文件和原文 revision。原始 YAML 编辑仅检查文档与声明格式，`apply` 在锁内比对 revision 后写入。插件加载时按自己的 schema、引用和依赖解析配置，并用运行时诊断报告问题。失败保留草稿和有效运行态，冲突可刷新和三方比较。热应用、下一轮、重开会话和重启对应不同提示。

单资源保存先持文件锁校验 revision，写入同目录副本，落盘后原子发布。多文件计划在共同目录准备版本文件和变更清单，以单一发布点切换整组配置。重启按清单判断继续发布或撤回未完成的准备文件。受保护的原始设置保留为人类和工具可编辑的文档，外部修改进入下一次 validate 并参与 revision 冲突检测。数据库 owner 修改用事务和发布记录实现同等语义。运行态切换失败时继续使用上一可用 generation，并展示已保存、待重试及应用失败的区别。

配置层固定为 bundled → global → workspace → session → launch。Agent profile 在选定后为所拥有的模型、提示与工具字段提供默认选择。权限仍由工作区信任与执行策略约束。映射递归合并，序列整体替换，树节点按稳定插件 ID 合并，删项和继承使用显式操作。禁止重复键、危险 YAML tag 和歧义类型。引号内标量按字符串保存。环境和密钥引用保留原文，运行期变量按已知作用域分段展开。未选中的供应商允许状态为未配置。未授权工作区的配置仅可作用于被授予的范围。

Go 实测用 `https://opencode.ai/inference/go/openai/v1`、`deepseek-v4.1-flash`、`OPENCODEGO_API_KEY`、`x-opencode-session: "$${session_id}"` 及客户端自身的 User-Agent。会话 header 在该会话的普通与辅助请求上保持一致。容量上限、实测上下文、每次输出预算单独表示。上线验证需要覆盖分片 tool call、推理字段继续传输、计量回放、断线/取消和超时统计。CLI 按最后结果映射退出码，`provider_timeout` 和厂商错误在工具及客户端中保留一致语义。 [OpenCode Go API](https://opencode.ai/docs/console/go/) · [Provider 配置模型](XBotv2/llm/api/contracts.py)

## 6. 共同存储格式与 Python 落地

当前 Python `state.sqlite3` 按进程及会话分布。线程 `rollout.jsonl` 以 `{seq,id,kind,data}` 记录输入接纳、执行、消息和处理结果，按协作投影更新 SQLite。C++ 已改为根 state/index SQLite 和有 header 的 `{format,seq,id,type,payload}`。二者使用同类物理媒介，权威状态的地址、事件 schema、artifact ID 及索引契约不同。同名 JSONL 路径会进入不同解析器。 [Python 路径](XBotv2/core/api/paths.py) · [Python append/replay](XBotv2/persistence/impl/stream.py) · [Python 存储设计](XBotv2/persistence/doc/design.md)

采用 C++ 配套报告定义的共同布局和版本化事件。一个数据根可由任一实现直接读写，两个进程竞争同一个 session writer lease。JSONL 保存可读的顺序事实，文件内容用 SHA-256 寻址，SQLite 保存结构化权威事实以及单独的可重建索引。Python 当前的流有界 I/O、owner 限表、幂等恢复、内容选择、reader lease 和文件组提交保留其语义。删除依赖 per-session 数据库位置、私有字节偏移和 Python 类名的跨插件协议。新建数据根采用公共格式。

| Python 模块 | 改造动作 |
| --- | --- |
| `persistence/api` 和 `impl/database.py` | 按 state/index 划分物理连接，保留一个有界写入口，为长查询提供受限快照读池。SQL 领域通过 owner 注册命名、带版本语句和迁移，业务层无需知道数据库路径或提交线程。 |
| `persistence/impl/stream.py` 与 `agentloop` 历史 | 实现公共 header、record codec 和 durable head。input/mailbox/compaction/turn 按共同事件记录。有界 replay 以固定文件切点构建 workset，分页使用位置索引。 |
| `session`、`jobs`、`team`、`todolist` 和 `interactions` | 统一 scope、job 和许可身份。会话与线程先准备再发布。待交互、队列和 crash 的取舍按共同协议对齐。fork 复制已提交前缀和可移植状态，排空读写 lease 后才销毁。 |
| `persistence/impl/artifacts.py` 与 `record_artifacts.py` | 不可变 blob 身份、媒体信息和作用域 ref 对齐。记录选择保留 manifest 中的 stream generation 和稳定记录范围，生成时绑定读 lease，实现跨端的相同读片段和校验和。 |
| `usage`、`compact`、`llm` 和 `context_builder` | 每次调用使用可去重身份，非对话模型调用单独记账。统一 logical provider/model/effort 表述以及实际计量。持久化工作集的引用，按需解析当前 artifact 路径和厂商可识别的 reasoning 前缀。 |

对新建数据根验收 Python 写入 → C++ 读写 → Python 再读，再覆盖反向交接。核对会话身份、工作集、用量、附件 SHA 和跨进程写锁。故障验收覆盖相同 ID 重试以及写入、投影、fork 或删除中断。

## 7. 改造顺序和发布验收

| 次序 | 交付与完成条件 |
| --- | --- |
| P0 首启与诊断 | 完成单 wheel 打包、准确退出码、mock 和单供应商首启、会话 header、缺钥诊断、可写数据路径和正常关闭。仓外安装测试与真实 Go 一轮对话均通过。 |
| P0 共同契约 | 冻结操作、能力协商、错误、流、输入、权限和持久版本。生成 schema 与黄金轨迹，两个 CLI/SDK 使用同一输入，对比语义投影、错误码和输出。建立多版本 reader/writer 的门禁。 |
| P1 插件 SDK 与生命周期 | 以官方示例验证 pip 安装和依赖解析，再迁移内置插件。外部插件仅使用公开类型，启动失败与卸载测试验证资源回收和原因可查。 |
| P1 配置编辑 | 全部 owner 资源在 TUI 可发现，并可用键盘操作。验证 schema 错误、保存冲突、多资源变更、运行态更新、密钥不进入日志或导出、配置无损往返。 |
| P1 持久化和互操作 | 完成当前公共 schema 和 fixture。CI 验收新数据根的双向跨端续聊、fork/delete、附件大文件、写入失败恢复、只读打开和并发会话。长期数据用维护命令验证完整性并重建索引。 |
| P2 交付与性能 | 覆盖安装包三客户端、API/ACP、用户可理解的诊断、恢复和离线模式。版本清单标清可用平台、沙箱、插件及媒体能力。安装包必须由同一提交和锁构建，具体结果链接回对应提交。 |

推进依赖为 `首启与关键入口修复 → 共同行为、格式与作用域定稿 → 用一次真实工作闭合 SDK、设置与存储 → 扩展能力与平台发行`。每阶段在可追溯的安装包和数据快照上验证，支持独立发布和回退。设置原文、工作区真实副作用、会话事实及供应商计量先齐全，才评价交互与执行是否改善。SDK 和新存储可用共享例子逐项接入，避免大批量更换实现后才进行第一次真实使用。

性能以同一机器、同一 fixture 和同一有界输出配置比较。分别测空会话、10 万记录会话、16 个并发会话、32 路订阅和 100 MiB 附件，并记录 p50/p95、RSS、fd、SQL/WAL/JSONL 写量及故障后首屏时间。首版候选门槛为热态状态查询 p95 ≤100 ms、10 万记录历史首屏 p95 ≤250 ms、关闭期间所有已接受写入都有确定结果。在目标机器校准后固定门槛；常规读取的内存增量受页、缓存和队列配置约束，随历史总量增长的回归应阻止发行。厂商往返时延单列。验收先用确定性 fixture 重放，再对声明支持的真实供应商执行模型、工具和取消的冒烟。

用同一份 100,000 条共享记录和 66,664 条子线程消息测量，Python 打开共享会话并恢复状态从 26.737 秒降至 2.870 秒，离线校验从 47.510 秒降至 6.829 秒。子线程增量直接写入同一历史列表，重建原生投影时按记录数和字节分批写入。线程摘要从 SQLite 的消息计时索引读取，单次查询耗时 52.638 毫秒，50 条最新展示记录读取耗时 124.486 毫秒。Textual 首次重建时，主线程首屏由 120 秒内未出现改善为 39.499 秒。打开子线程用了 9.210 秒，其中 8.720 秒在启动运行实例并恢复工作集。Maya 同一夹具的首屏为 29.973 秒，打开子线程为 0.216 秒。两端都显示最后一条子线程消息，源日志 SHA-256 保持一致。两端的正常打开与离线校验均拒绝重复使用已完成的输入身份，问题日志保留原字节。这些数据来自单次本机观察，冷启动、并发与 p95 门槛仍待验收。 [共享会话](../.cache/xbot-dev-prod/long-shared-history/store/sessions/long-history/threads/main/rollout.jsonl)

Textual 直接分页浏览未运行的子线程。复用同一夹具的原生投影时，`/thread` 到显示最新消息用了 0.427 秒。Page Up 翻过首批 50 条消息，看到编号 33,282 的合成回合，源日志 SHA-256 保持一致。在另一场实际终端会话中，子线程保持未运行直到服务端恢复它，原视图随后跟上实时消息，Esc 返回主线程。 [长会话](../.cache/xbot-dev-prod/long-shared-history/store/sessions/long-history/threads/main/rollout.jsonl) · [实时子线程](../.cache/xbot-dev-prod/archived-thread-live-x3kv02gq/data/sessions/release/threads/reviewer/rollout.jsonl)

同一夹具的 Python 分段测量中，公共日志扫描用了 3.1 秒，子线程重建用了 32.7 秒，其中 24.3 秒用在子线程的原生日志和索引批次。新会话导入和共享会话的全新原生投影会在发布前按原有边界分批落盘，每批只执行一次索引投影和校验。进程内重试会重新绑定本轮准备目录的写租约。故障回归在第二个批次的索引更新时注入失败，核对会话仍未发布并可以用原 ID 重试。原安装版与只应用投影优化的版本顺序运行时，Textual 冷首屏从 45.228 秒降至 35.663 秒。租约修复后的独立复测中，首次显示用了 34.604 秒，归档子线程的最新消息在 0.468 秒内显示。每次正常退出后共享日志的 SHA-256 保持一致。首次显示仍需等待完整原生投影。 [恢复实现](XBotv2/persistence/impl/stream.py) · [焦点回归](../.cache/xbot-dev-prod/cold-open-staged-python-focused.log) · [最终复测](../.cache/xbot-dev-prod/cold-tui-python-m9z_jvwz/sessions/long-history/threads/main/rollout.jsonl)

Textual 在主线程可读后先显示最近一页，由后台任务恢复归档子线程。同一窗口可以阅读、编辑草稿或退出。恢复完成后才打开本地监听并接入，同时恢复原有翻页和提交。连续两次开同一夹具的独立副本，终端分别在 14.795 秒和 13.478 秒显示历史。第一次在恢复期间退出，监听从未出现且没有发布原生投影。第二次在 47.176 秒完成接入，归档子线程在 0.698 秒内打开。两份源日志保持原字节。测量时同机正在编译 C++，完整恢复耗时与上次独立样本分开看。 [交互实现](XBotv2/tui/impl/app.py) · [提前退出会话](../.cache/xbot-dev-prod/cold-tui-python-loz5rtdg/sessions/long-history/threads/main/rollout.jsonl) · [完成接入的会话](../.cache/xbot-dev-prod/cold-tui-python-37gzlyi9/sessions/long-history/threads/main/rollout.jsonl)

普通历史页和展示页复用工作集已有的有界批量读取。按消息位置恢复原顺序，展示页在读取过程中生成短预览；工具参数仍依据调用者及其位置读取，正文按需展开。六项焦点回归覆盖 150 项的跨批次页面、跨页工具参数、大正文、原文件字节和压缩后的历史。C++ 结束编译后复测同一大历史夹具，Textual 在 9.415 秒显示主线程最近一页，33.767 秒完成接入，0.402 秒打开归档子线程尾页，退出后共享日志 SHA-256 一致。 [焦点回归](../.cache/xbot-dev-prod/history-batched-pages-tests.log) · [会话](../.cache/xbot-dev-prod/cold-tui-python-_8b8z752/sessions/long-history/threads/main/rollout.jsonl)

主线程启动登记子线程身份和父子关系，归档的普通分页、正文和附件直接从共享工作集读取。提交或显式恢复通过 Session 的原有打开入口，只为目标子线程准备原生日志和运行实例。子线程的只读浏览使用正常历史视图，启动预览界面已移除。三子线程回归覆盖了跨页工具调用参数、附件范围读取、独立唤醒和重开后复用。原生轨迹和原生日志导出仍需为请求的线程准备本地投影。 [Python 恢复入口](XBotv2/shared_runtime.py) · [会话管理](XBotv2/session/impl/manager.py) · [Codex 的子 Agent 恢复](https://github.com/openai/codex/blob/main/codex-rs/core/src/agent/control/spawn.rs)

同一份 100,000 条共享记录和 66,664 条子线程消息的冷副本在 7.036 秒可用。`/thread review-log` 在 2.150 秒显示归档尾页，过程中没有生成该子线程的原生日志，主线程的共享日志 SHA-256 保持一致。主线程就绪及打开归档时的进程 RSS 分别约为 351 和 355 MiB。单独打开共享读取器的进程从约 36 MiB 升至 238 MiB。共享日志扫描仍保留全部子线程消息和 33,332 个已完成子输入 ID，进程的基线内存仍随历史而增长。回收空闲运行实例可以释放执行器工作集，无法释放共享日志持有的数据。下一步用持久位置索引查找归档页和精确核对完成 ID，进程只保留线程目录、当前页及有上限的缓存。超大子线程显式唤醒的时延也需单独验收。 [终端使用的持久日志](../.cache/xbot-dev-prod/cold-tui-python-5wggkbq1/sessions/long-history/threads/main/rollout.jsonl)

Maya 已对齐按需子线程恢复。三子线程交接中，它只唤醒提交所选的 `write` 线程，Textual 随后打开同一共享会话读到了该线程新保存的回合。 [C++ 产品报告](../xbot_cpp/PRODUCT_RUNTIME_REFACTOR.md) · [交接会话](../.cache/xbot-dev-prod/maya-deferred-resume-d4_pisws/sessions/long-history/threads/main/rollout.jsonl)

Python 共享读取器现用 SQLite 可重建索引保存子线程消息的位置、工具调用归属、计时统计、已结束的子输入 ID 和主线程输入回执的位置。归档列表从索引取计数与耗时，打开历史页后才读取该页对应的 JSONL 正文。已完成输入按完整 ID 精确查重，历史截断同时移除被替换的位置与调用索引。索引使用有界页缓存，在打开写租约时从共同日志重建。活跃主线程仍保留模型所需的工作集。

独立共享读取器在 10,000 和 100,000 条记录时，原 RSS 约为 56.1 和 239.0 MiB，索引版约为 38.6 和 39.7 MiB。对应扫描耗时从 0.23 和 2.72 秒变为 0.35 和 3.69 秒。同一大夹具在实际 Textual 终端中 7.47 秒可用，归档尾页在 0.243 秒显示，打开前后的进程 RSS 约为 151 和 154 MiB。只读浏览未生成子线程原生日志，共享日志 SHA-256 一致。36 项共享存储、子线程、计时和附件回归通过，涵盖线程列表零正文读取。C++ 尚需接入同类索引。 [规模测量](../.cache/xbot-dev-prod/shared-index-rss.log) · [正常终端使用的日志](../.cache/xbot-dev-prod/cold-tui-python-uc604rqm/sessions/long-history/threads/main/rollout.jsonl) · [Python 回归](../.cache/xbot-dev-prod/shared-index-python-tests.log)
