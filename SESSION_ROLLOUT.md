# Python 会话日志契约

每个线程的 `sessions/<session>/threads/<thread>/rollout.jsonl` 保存已提交的会话事实。Session 管理会话与线程身份、父子关系、标题和归档发布。AgentLoop 管理日志里的语义及其读模型。通用存储管理顺序写入、同步、租约和读写作用域。插件继续维护各自的状态。

## 接口与记录

- `head()` 返回日志的物理末端。调用方将消费位置保存在自己的投影中。
- `append_batch(expected_offset, events)` 在单写者租约中追加一条版本化 UTF-8 JSON 记录。换行标识一个完整的批次。调用成功前完成同步，返回批次后的字节位置。在相同偏移重试相同批次时核对已有字节。其它偏移或内容冲突时拒绝追加。
- `read_page(after_offset, through_offset, limit, budget)` 从已知边界读取完整批次。`copy_prefix(output, through_offset)` 流式复制同一稳定前缀。indexed_reader(through_offset) 在一次历史页读取中复用同一个文件描述符，按已知区间读正文。页和单批次都有字节预算。页至少返回一条完整记录。
- 文件不保存运行时回调、传输帧或凭证。日志内部事件有明确的类型与版本。消息正文按 ID 定义一次；历史编辑及 compact 记录替换范围、来源和替换消息。执行开始、追加输入和结束分别记录。追加输入事件只包含新接纳的输入 ID。模型实际采用的上下文用稳定引用表示。请求专属的注入或改写正文首次出现时存入日志，后续请求可引用它们的定义位置范围。SQLite 仅索引内容摘要和定义位置。

普通输入的正文写在 `inbox_updated/inserted`。成为模型历史时，`input_promoted` 记录同一 ID 和是否开启回合。排队期间有编辑时引用编辑后的版本。技能等钩子实际改变了正文时，`messages_committed` 只保存必要的另一份内容。Compact 写入 `history_edited` 和事务结尾，旧 transcript 仍可翻页读取。

`XBotv2.agentloop.impl.rollout_replay.replay_requests` 按原始事件顺序恢复模型请求。它使用当时的 system 和工具定义、历史范围及请求专属注入。它可以在 SQLite 投影和原插件都未加载时运行。包含媒体或外置结果的请求还需要当时的不可变对象，完整导出包包含这些对象。回放的边界是交给 provider 适配器的逻辑请求。原始 HTTP 请求、临时流式增量和辅助模型请求各有自己的生命周期，早期没有写请求事件的 rollout 也无法补回当时的提示词。

Codex 用 session metadata、turn context、response item 和 compaction 等记录恢复会话。精确的 provider 传输请求另由可选的 rollout trace 保存。[Codex 会话重放](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/rollout_reconstruction.rs) · [Codex Rollout Trace](https://github.com/openai/codex/blob/main/codex-rs/rollout-trace/README.md)

DSH 的存储接口直接接收运行时 `SessionEvent`。请求头、上下文和压缩事件可按顺序折叠恢复，JSONL 后端负责追加、同步和损坏尾部处理。[DSH Session](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/session.md) · [DSH 持久化](https://github.com/deepseek-ai/deepseek-harness/blob/master/docs/subsystems/persistence.md)

## 提交与恢复

AgentLoop 在未提交的 SQLite 投影事务中验证并应用同一批事件，接着同步 JSONL 并把新位置与投影一同提交。这样业务校验失败不会向日志写入无效事件。日志同步成功后即成为权威事实，投影提交失败时从旧游标重新应用已提交后缀。进程崩溃后，写者持租约处理不完整的最后一行。完整记录出现格式或顺序错误时保留现场并报告错误。可重建索引由 AgentLoop 定义，它的事务与通用插件数据相互独立。

线程目录和可变元信息由 Session 直接按索引读取。主线程恢复只读当前模型工作集和本线程未投影后缀；子线程浏览只请求历史页，执行时才加载它的工作集。历史查询按 SQLite 保存的批次位置、事件号和消息序号直接读取正文。输入状态和回合结束也通过位置读取相应事件。全量重建只在投影缺失或显式重建时逐批执行，内存只需一个批次与当前操作的索引页。长工具结果、附件与其他大正文通过不可变对象引用按范围读取。Compact 更新工作集和来源关系，保留原轨迹。

## 归档与用户入口

审批和问答通过交互面板调用既有类型化接口。导入导出通过同一归档服务。导出固定日志前缀、Session 提供的元信息和可解析的附件；导入在暂存作用域校验并构建读模型，完成后才发布。导入的运行中任务标记为中断，原排队输入可在轨迹里核对。归档消息或工具正文在 TUI 中每次加载一页，折叠时释放内容。

移除 `/thinking` 和审批、问答的四条本地命令。Think 流式展示，完成后自动折叠，仍可用 Ctrl+O 或鼠标展开。`/details` 控制工具详情显示，Ctrl+O 操作当前显示的折叠块。`/settings` 是统一设置入口。`/setup` 和 `/agent-new` 目前是打开特定设置操作的快捷入口，和设置存在入口重叠。`/debug` 提供连接与事件游标诊断。本次其余命令名称与行为保留。

## 规模核对

格式 4 使用每批 128 条的确定性夹具。每批 compact 后保留一条摘要作为工作集。两个规模分别在独立进程中恢复工作集并连续翻 20 页，每页 50 条。读取量为实际读取的 JSONL 批次字节数，RSS 为读取进程的峰值。

| 历史消息 | 恢复工作集 | 50 条翻页 p50 | 每页 JSONL 读取量 p50 | 单页最多读取批次 | 峰值 RSS |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 2,048 | 5.19 ms | 5.73 ms | 27,408 B | 2 | 46.25 MiB |
| 100,000 | 5.47 ms | 6.79 ms | 27,666 B | 2 | 46.04 MiB |

两组对应约 0.46 MB 和 22.69 MB 的 Rollout。该测量覆盖已有投影的冷进程恢复和连续历史分页。另有从空投影恢复整份日志的测试，核对回合、compact 后的工作集，以及按页读取的实际批次位置。
