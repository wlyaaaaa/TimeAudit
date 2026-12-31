# TimeAudit 数据与接口

本页供维护代码、查询数据和恢复面板时查阅；机器的实际任务、路径、端口占用和运行状态以 PCConfig 与现场结果为准。

## 与 PCConfig 的交界

PCConfig 的实况服务把本仓读口加载在独立包内。供它读取的模块在包内相对导入同仓依赖，直接从本仓运行脚本沿用原入口。实况服务正常重载后使用读口的新版代码。

PCConfig 负责计划任务的安装、登记、重建和机器恢复。任务 Action 调用的采集和处理脚本由 TimeAudit 维护。面向实况的即时指标及其口径见下文，活动区间和用电结果由本仓的 `personal_activity_reader.py`、`log/power-today.json` 等出口提供。PCConfig 的当前消费入口见它的实况数据接口合同，缺源在 TimeAudit 补。

迁移中的兼容计算和继续放在原处的采集组件仍由 TimeAudit 负责业务语义。对应位置如下：

- `E:\PCConfig\tools\remote-computer-mcp` 的 `computer_panels_a.py`、`computer_panels_b.py`、`public_computer_panels.py` 自己查TimeAudit重算使用时间、应用、卡顿、用电，本仓出口上线后收回本仓，届时删掉后端里的重算
- 卡顿留现场和内存黑匣子不搬：同目录 `freeze_capture.py`、`wait_chain.py`、`live_kernel_dump.py`（跑在实况后端服务里），`E:\PCConfig\tools` 的 `Get-MemoryFreezeEvidence.ps1`、`Invoke-MemoryFreezeDiagnostics.ps1`、`Get-DesktopFreezeSnapshot.ps1`、`Get-ComputerStutterDiagnostic.ps1` 和任务 `PCConfig Memory Diagnostics`
- 剪贴板守护脚本 `E:\PCConfig\tools\Start-TimeAuditClipboardCollector.ps1`。

## 采集到展示

| 路线 | 输入与写入 | 用途 |
| --- | --- | --- |
| 主采集器 | `main.py` 调度四个 worker，经 asyncpg 写入 PostgreSQL | 硬件、进程资源、前台窗口与进程生命周期 |
| 前台使用记录 | `TimeAudit.ahk → log/buffer.csv → ingest.py → app_usage_logs` | 保留空闲、睡眠、锁屏语义的使用区间；与主采集器独立 |
| 展示 | Grafana 查询同一数据库 | 看板可以聚合时间桶，不能把聚合粒度当传感器实际采样频率 |

主采集器的硬件、帧率和前台心跳以 1 秒调度，全进程资源扫描以 3 秒调度且同时只运行一次；慢扫描未结束时跳过下一次慢扫描，不堵快通道。较慢传感器可能复用最近有效缓存。

游戏监控随主采集器加载。game_overlay.py 识别前台游戏，game_overlay_window.py 从 RTSS 读取快捷键切换后的布局状态、图形接口和坐标，从 MSI Afterburner 的 MAHM 读取传感器，用 Pillow 和 Windows 分层窗口统一绘制。监控颜色由桌面合成，游戏的缓冲区格式不参与配色。RTSS 继续采集，PCConfig 关闭 RTSS 的游戏内绘制，避免重叠。切走、前台探测失效或主动隐藏时撤下浮窗。切回游戏后重新取帧。

硬件采集器每秒读取一次同一前台游戏 PID、程序名的 RTSS 累计交帧数，包含已送出的插帧。用相邻有效计数之差除以单调钟的实际秒数，取 0.5 至 2 秒的批次。RTSS 没有合格计数源时，已有 PresentMon 用 --v1_metrics --no_track_gpu --no_track_input --no_track_display 取同一进程、同一交换链的连续交帧。切走再回来、切换来源、计数重置或数据中断后先取新基线。浮窗仍每 100 毫秒核前台，新一拍到即更新，显示时才四舍五入。

前台探测相隔不超过 2.5 秒且实时核对仍是同一进程时，保留浮窗身份，旧帧率仍只显示一秒。切回游戏后清掉上段 PresentMon 帧窗口，PresentMon 重新启动时清掉所有旧窗口。收帧期间每五秒清理超过五秒没更新的窗口。

游戏样本的 `measurement_quality.game_displayed_fps` 保存这次原精度帧率。零新增帧为 0，缺测为 JSON null。切换时身份待确认的一拍记 `fps_identity_pending`，不以窗口均值补数。`game_fps_10s` 只取同一前台段中最近十秒内结束的连续整批，至少两批，按总帧数除以总秒数计算。原始 `current_fps` 只供核对末帧耗时，`fps_average_frames` 记录均值的样本数。

浮窗线程把同一拍写入会话共享区 `TimeAuditGameDisplayedFPS`。原 16 字节小端 `<IId` 依次为前台游戏 PID、采样时的 GetTickCount 毫秒低 32 位和帧率。其后追加 `<dddI`，依次是结束时刻的 Unix 秒、十秒平均、最低 1% 和写入序号。序号为偶数且前后相同才读。切走清 PID，帧率缺值用 -1。重复绘制不刷新样本时间。详见 [游戏监控](DIAGNOSTICS_OPERATIONS.md#游戏左上角监控)。

本机实况的 `Global\TimeAudit.LiveMetrics.v1` 保持原 120 字节不变，从偏移 120 追加 2048 字节 UTF-8 JSON，尾部补零，同一写入序号覆盖整拍。含帧源、计数批次摘要、原精度帧率和缺测原因。硬件前台 PID、程序名都与当前前台记录一致时，附带本机识别用的 `focus`，含进程号、程序名、路径、父程序和切入时刻。路径不对外展示。旧读者照读前缀，本地流量插件共享区不变。

`game_live_reader.py` 接收实况读出的同拍共享样本，缺少共享扩展时才查数据库最新一拍。游戏用原精度 `game_displayed_fps`，数据库路径用 `public.frame_rate`，`frame.at` 取批次结束时刻。两路都核对前台心跳、前台记录和帧源的进程号、程序名与切入时间。有效的零帧照报，切走、锁屏、跨前台段、身份待定或缺计数时 `game_fps` 留空，`fps_reason` 给原因。同一采集实例第一次完整采样前，只有系统计数的记录标为 `starting`。历史首拍跳过这类记录、待确认身份和采样中途切窗的记录。需要浮窗判断的程序在等待身份时保留未知状态。批次起点必须同时满足两路切入时间。前台和帧各在满 15 秒时失效。通用 `frame.fps` 可来自其他出帧程序，`frame.fps_basis` 区分游戏交帧数 `displayed` 和批次或多帧窗口估算 `mixed_estimate`，不拿估算值或旧帧补游戏读数。

采集器仍在登录后启动。登录任务缺少 SESSIONNAME 时，先用 qwinsta 确认当前会话是否为本机控制台。远程会话或无法确认时仍由 WMI 检查，跳过 AI 后台桌面。登录任务在启动 Python 前先让 Windows typeperf 取最多 120 拍 CPU 和可用物理内存，写入本次启动独用的 log/boot-*.tmp。Python 只接收早于自身第一拍至少 0.75 秒的完整实测行，按本机物理内存总量换算占用，缺拍不填。启动线程稍后清除临时文件。加载传感器等依赖前，同进程线程先取 Windows CPU 使用率和物理内存占用，每秒一次，十分钟后结束。主循环只把全量样本之间缺的实测点按时刻送入原队列，来源 windows_startup_counters，其余指标留空。live_usage 按系统启动事件 12 和首次本地登录事件 21 给出 pre_login_spans。

启动计数按实测时间依次占位，后台逐份保存。首个全量硬件样本同时发起进程扫描，不等启动计数全部刷盘。首扫建立差分基线，后续仍按三秒时段扫描，有实际活动才记入进程明细。强制停机时，启动线程还没交出的点和队列里尚未保存的点都可能丢失。

硬件、进程活动和切窗共用原待写队列。采集器按入队顺序占位，将暂存文件的写入、读取和删除交给已有工作线程，只有事件循环改队列。每路等自己的临时文件写完、刷盘并换名，通常按入队顺序写库。正常直写最多保留四份未确认样本，第五份到来、数据库断连或正常停机时，未确认样本转存到本机。写库时已经开始转存的，提交后还要等该份转存结束才清除。硬件自身写盘慢仍会跳拍，已漏的拍不补造。

只有进程活动或切窗写库超时，重连后才优先逐份补写硬件样本。最多检查 32 份硬件或类型未知的候选，遇到仍在保存的候选或已用满 2 秒就不再取下一份，随后回到原队首重试。硬件补写成功不代表队首故障已恢复。

确认正式待写文件的内容损坏或缺少必填字段时，保留原始字节，改名为 `*.json.<唯一编号>.corrupt`，移出队列并记录采集缺口。读写冲突或改名失败时保留原队列项重试。

待写超过四份时，队首超过 15 秒的普通硬件样本可以按原顺序合批补写。每批最多八份，只合并已写成本机文件、在同一个北京时间月度分区内的连续旧样本。遇到进程活动、切窗、启动计数器或新鲜样本就停。后续记录无法打包或整批写库失败时，回到队首逐条处理，仍按时间戳去重。只清除已确认提交的本机副本。正常采集不等凑批。

进程活动逐批按观察到的身份去重，未登记的身份和进程起止记录共用同一批量登记方法，按固定顺序取得进程键，再按原样本顺序写入。采集器启动时预热分区，唤醒或其他超过 60 秒的墙钟间隔也会复查分区。最近两天的进程汇总在启动、上次维护成功满 12 小时或失败重试到期时执行，单独复查分区不改变汇总时间。汇总等第一批确有进程记录的事务提交后再开始，只有窗口探测回执不算。最多等到原有的 30 秒启动宽限期结束。CPU 繁忙时沿用原有等待条件。首批活动的身份准备、登记、写入耗时和汇总开始时间见 `telemetry.log`。

总心跳、进程起止健康回执由已有工作线程写入，各自同一时间只写一份。慢写期间照常采样，写完再报最新结果。总心跳正文和文件修改时间都取已入库硬件的原采样时刻，进程起止回执的文件时间取检查所在拍。补写心跳单独记录正在补写的时刻，不能证明当前硬件读数已到达。

每轮的 CPU 总占用和公网收发速率随同硬件样本发布。CPU 总占用取 Windows `\Processor Information(_Total)\% Processor Utility`，由计数器按处理器频率折算，超过 100% 按 100% 显示。预热、采样中断和计数器不可用时留空。公网速率按物理网卡的公网 IP 流量计，排除本地流量及虚拟网卡重复计数，有线和 Wi-Fi 同时出网则合计。旧历史仍是采集当时的口径。

网速优先连续显示。每张物理网卡分方向取 Windows 单播字节差，扣除链路头开销，再按同一拍观测到的局域网字节占比扣掉本地流量，最后按单调时钟的实测间隔换算、合计。若逐包统计的公网字节超过网卡总量，而本地字节仍在范围内，就直接从网卡总量减去本地字节。上下行均不超过对应的网卡总速率。突发流量、部分漏包和采样时刻错位会使单秒有误差。无可用样本、休眠或换卡后重新取基线时留空，不沿用上一秒。

网络采集仍在原进程内。`public_network.cpp` 编译的 `TimeAuditNetwork.dll` 在内存里按网卡和对端合计字节，Python 每拍只做一次分类汇总。逐包数据不写盘。Wi-Fi 使用随机地址导致硬件地址对不上时，按唯一匹配的物理网卡描述识别。

硬件采集器统一连接和释放 NVIDIA 的 NVML 接口。进程采集在同一把锁内借用当前句柄，显示器重新枚举、显卡读数失效后会跟随硬件采集换用新句柄。主接口缺测时，已有的 LibreHardwareMonitor 采样可逐项补入 5 秒内的核心频率、显存频率、温度和负载。板卡功耗只用对应的瓦数读数，不用百分比或芯片功耗代替。

同一轮读数写入 TrafficMonitor 的既有 `Local\TimeAudit.LiveMetrics.v2` 和供本机系统服务只读的 `Global\TimeAudit.LiveMetrics.v1`，由现有提权采集器每秒更新。后者为 120 字节小端结构 `<I4xQ13d`。顺序号为奇数表示正在写，读前读后必须是同一偶数。第二项是发布时的 Windows `GetTickCount64` 毫秒值，其后依次是公网发送/接收 B/s、CPU 占用 %、物理内存占用 %、CPU MHz/封装 W、GPU 核心 MHz/板卡 W/显存 MHz、CPU 封装 ℃、GPU 核心 ℃、探测 RTT ms、原样本的 Unix 秒。NaN 表示对应字段缺测。发布未完成、发布时钟无效或样本超过 3.5 秒时，消费者不认作当前值。

- `context_worker.py`：窗口身份、标题、模式和聚焦时长，写 `fact_process_context`。前台切换按原采样时刻先写现有 `PendingTelemetry`，数据库恢复后顺序补写，数据库提交成功才清除本机副本。
- `activity_worker.py`：同一系统快照里的进程身份及 CPU、磁盘、I/O 等差分，写 `fact_process_activity` 和 `dim_process_registry`。进程网络流量按连接数占比近似分摊，不是精确流量计。补写按原样本的进程号和创建时刻识别进程实例。已登记且原身份相符的沿用原进程键，无法确认时仍按该条原记录登记。
- `hardware_worker.py`：整机硬件与帧率，写 `fact_system_hardware`。NVML 无效数据不截成正常值；使用有效 LHM 回退，否则存 NULL，历史异常保留。
- `lifecycle_worker.py`：按 Windows 进程创建时刻记录 START，从同轮系统快照取父进程，在进程存在时保留绑定同一实例的句柄。原路径或签名取不到时保留未知，签名缓存随文件更换失效。EXIT 未从句柄读到退出码时写 NULL。结果写 `fact_process_lifecycle_events` 和 `dim_process_registry`。单次写入限 15 秒，取连接和归还连接各限 5 秒。超时后 2 秒用当前连接池重试原事件，复用已解析的进程键。

首次连接数据库前就开始扫描进程起止，连上后再登记存活进程。同一轮扫描只唤醒一次事件循环，仍逐条入队。成功日志按分钟汇总条数，写入异常仍即时记录。已有事件直接取出，每次最多 128 条，不等凑满。先批量登记本批不同身份，再按原顺序用同一事务写入事件。批内同一进程实例的 START 和 EXIT 共用进程键。失败后保留原批重试，提交成功才更新实例映射。

连接池不可用、队首等待满 5 秒或上次暂存还没补完时，主采集器每秒检查一次，将尚未保存的起止事件（含正在写的一批）交给 `PendingTelemetry/lifecycle`。同一时间只暂存一批，硬件不等它。取批、转存和确认由起止通道依次处理，写库中途转存仍沿用原批的进程身份。重新启动后先补旧文件，按文件顺序分批回放。文件内所有批次全部写入成功才删除，重复写入按原事件主键去重。停机前未及暂存的几秒仍可能缺记录。

### 实况读取和水位

PCConfig 的 `registries/live_refresh_policy.json` 管页面取数节奏及判旧；TimeAudit 管原采样、入库和聚合含义。重页外层轮询可比历史产出快，不会重新采样。排查时先区分原样本、聚合窗口结束和页面读回时间。

| 实况读数 | TimeAudit 生产入口 | 最近一次成功看什么 |
| --- | --- | --- |
| 即时硬件、当前功耗与盘 I/O；历史图 | `hardware_worker.py` 的同轮共享内存和 `fact_system_hardware`。PCConfig 即时读口约五秒读回；24 小时曲线分钟级，七日和长期在后台分组取。 | 即时用共享内存原始样本时间；历史用该图对应表的最后有效样本与实际窗口。入库证据从 `timeaudit_health.py` 的 `database` 读，采集心跳不补历史缺口。盘容量、目录盘点和自动清理由 PCConfig 供数。 |
| 卡顿、帧率、程序无响应 | `hardware_worker.py` 采 RTSS 或 PresentMon；`activity_worker.py` 写原进程无响应观测；`smooth_history_reader.py` 读取当天和七日证据；卡死留现场仍由前述兼容程序采集。历史面板半小时重算。 | 查 `fps.sources_at`、`stutters.observed_at.game/hang`、`program_sampled_at` 和窗口覆盖；现用帧源状态另从 `timeaudit_health.py` 的 `database.fps_state` 看。无需收帧的明确活动窗和应收未收分开。 |
| 用电汇总和功率曲线 | `fact_system_hardware` 的功耗字段供历史及近况曲线；`telemetry_watchdog.ps1` 写 `log/power-today.json`。实况当天功率曲线有一分钟子档，区间统计沿半小时档。 | 查曲线的最后有效样本和覆盖；日用电另核原回执的 `written_at` 及日期。CPU/GPU 估算与整机传感读数范围不同。 |
| 谁在占 | `activity_worker.py`、`context_worker.py` 产进程、资源和前台证据；PCConfig 的 `computer_panels_a.py` 取已完成查询。24 小时争抢一分钟重读，其它历史汇总和七日争抢半小时。 | 当前看本轮进程样本；历史看各面板的成功读数和窗尾。遇到面板查询失败，单看主采集器是否健康还不能定已修复。 |
| 电脑和手机使用时间 | `TimeAudit.ahk` 记录、`ingest.py` 入库，`personal_activity_reader.py` 读用机区间。`live_usage.py` 读取 Windows 电源事件，把成对确证的关机和睡眠段裁到查询窗。转储头与同一轮启动、同停止代码的事件对上时，另给蓝屏起点至重启区间，使用时间按离线计。单有重启时点时，前面的空白仍是缺记录。PCConfig 半小时读历史，手机联显仍取原手机收取。 | 查 `log/ahk_health.json` 的 `committed_until_utc`、`log/ingester_heartbeat.json` 及 `app_usage_logs` 的实际入库覆盖。电脑电源窗口独立于用机活动水位，手机用自己的采集水位。 |
| 安全事件及数据库大小 | `lifecycle_worker.py` 和 `dim_process_registry` 提供进程起止、签名及提权；PCConfig 另读 Windows 防护/更新及原系统审计。数据库大小由 PCConfig 的存储读口每小时执行原 Grafana 查询。 | 生命周期看 `log/lifecycle_health.json` 及最近实际已入库批次，审计看分类本身的读数和事件时间。大小看存储页的 `database.at` 及该项读取结果；最近一次数据库写入时刻不是容量查询时刻。 |

游戏身份由现有启动器登记和 Windows 游戏名单核对，显卡驱动档案只作对应佐证。实况以 LocalSystem 运行时，`game_catalog.py` 用 PCConfig 的 `registries/remote_computer_mcp.json` 中 `boot_service.interactive_user_sid` 找到交互用户，按该用户的注册表和本地应用目录读 Steam、Windows 和 NVIDIA 游戏名单。普通用户照常读取当前账户的名单。对未列名的游戏，实时和历史都可用同一前台时段、PID 和程序名下的 `game_displayed_fps` 键确认身份。值为空只表示缺帧率。历史取每段跳过待识别状态后的第一拍，旧场次按程序最近的使用段找候选，再核对前台身份。没有正式名称时，实时名称留空，历史用可执行文件名区分场次。浏览器、启动器等明确的非游戏仍排除。缺少浮窗证据时，名单外普通程序按非游戏算，有线索但认不出的程序保留未识别。`game_unrecognized_seconds` 计已经观察但仍未识别的时长，`game_complete` 保留原来的合格游戏帧覆盖判断。

流畅与游戏能效共用 `game_recording_basis=foreground_or_usage`。主前台表或 AHK 用机表任一路已记到，就有录制证据；身份与帧数继续用原来的同名交集和原实测。只把两路都没记录的区间给 `game_uncovered_spans`（Unix 秒起止对），已确证的关机和睡眠由 PCConfig 按电源时段扣除。相邻已记录区间之间至多 2 秒属原采样间隔。窗尾至多 42 秒，且健康 AHK 的连续前台观测覆盖整个窗尾，才按仍在写处理。查询期间晚于截止的新一拍可以证明横跨截止的同一连续段；后来才恢复的一拍不能覆盖前面的停采。最新原生前台行仍未封闭、采集心跳新鲜且 AHK 健康前台 PID 一致时，只把它同 AHK 连续观测重叠的缺段列为 `game_recording_pending_spans`（Unix 秒起止对）。即使窗尾在 42 秒以内，也先保留这部分待封区间。等待封段期间，游戏身份和计数完整性仍只看原证据。功耗保留原 `game_unjoined_seconds` 作诊断。2026-12-10 08:35 实际整日窗两源合起来没有漏录，原来总数来自两路不同步及晚闭合；单路异常照原健康诊断查。

## 表与关键含义

原始表、索引与扩展见 [schema.sql](schema.sql)，七天帧图用的分钟表和读取函数见 [frame_minutes.sql](frame_minutes.sql)。进程的远端地址串完整保存在 `fact_process_activity.proc_remote_ip_port`。网络覆盖索引只附带收发速率和连接数，面板需要地址时回表读取。

| 表 | 记录 | 分区 |
| --- | --- | --- |
| `dim_process_registry` | 稳定 process_key、路径、父进程、命令行、签名和提权状态 | 不分区 |
| `fact_process_activity` | 进程资源采样（内存 `proc_ram_mb`、CPU、GPU、显存、磁盘、网络、线程），留 60 天 | 周 |
| `activity_app_hour`、`activity_app_day` | 每个程序按小时、按天的汇总，长期留；查几天到几个月的占用先用它，写法见技能 `timeaudit-diagnostics` | 不分区 |
| `fact_process_context` | 前台会话及 duration_ms | 周 |
| `fact_system_hardware` | 整机硬件采样 | 月 |
| `hardware_frame_minute` | 30 天帧率与单帧耗时的分钟统计，滚动留 30 天（滤除动态壁纸帧率与单帧耗时噪声） | 不分区 |
| `fact_process_lifecycle_events` | 进程生命周期事件 | 不分区 |
| `app_usage_logs` | 可重叠的前台使用区间 | 不分区 |

`proc_cpu_usage` 按机器逻辑核数归一到 0–100%；进程 GPU 计数按 NVIDIA 独显身份匹配，不混核显或虚拟显示器。进程 GPU 利用率、专用显存和共享显存分别保留已测的 0，该拍没有该进程的对应读数就存 NULL。应用榜和趋势的均值按各字段有效样本计算，查询跨旧采集时段时，旧 0 仍混有缺测，无法逐笔还原。`window_mode` 中 2 为全屏/无边框、3 为普通窗口；`duration_ms` 是聚焦毫秒数，跨睡眠/锁屏区间截断。`signature_status` 与 `is_elevated` 的失败值表示未知，不据此断定恶意。

查询事实分区表须明确时间范围；使用区间须按查询窗裁剪、合并重叠，不能只按起点筛选后累加。原生内存黑匣子、个人活动读取与诊断摘要分别遵守各自已有接口文档，不拿主采集器心跳证明所有来源已落库。

### 七天帧率和单帧耗时

实时读口 `public.frame_rate` 和历史读口 `public.frame_evidence` 只接受同一来源、时间递增、计数非负、时长 0.5 到 2 秒的 RTSS 或 PresentMon 批次。两者都按交帧数除以实测秒数，优先使用单调钟 `seconds`，旧批次用结束减起始。身份待确认或有游戏标记却没有合格计数时留空，旧浮窗数和末帧倒数都不补帧率。只有未记游戏标记、批次或拒收原因的旧样本，才可单列多帧窗口估算。

`public.frame_minutes(first_at, last_at, true)` 包含两端，按 `m` 排序读取。每分钟 `cur` 是末次有效帧率，`av` 是不重叠批次总帧数除以对应实测秒数，`lo` 是瞬时低帧率最低值，`ft` 是有效逐帧耗时峰值。帧时拒收和零帧批次不填峰值。七天图每五分钟合并或其他跨格统计用 `public.frame_totals` 同口径的 `frames` 和 `seconds` 分别求和再相除，不平均各格。只有多帧估算时不填计数平均，`fps_estimated` 标明估算。原二参数旧版单帧折算接口仅供旧标签。首尾和缺失、未完成分钟在查询边界内回读硬件，完整七天含首尾共 10081 行。

硬件按原采样时刻唯一。插入成功后在同一事务累加对应分钟，迟到或重叠的批次触发该分钟回读。补算按起点、终点、采样时刻排序，与上次采纳批次重叠的整批跳过。首次按半小时回填，用同一快照的采样数识别并发写入，变化的分钟再单独补算。原清理任务通过探测回执清理触发器滚动保留 30 天；动态壁纸进程（`wallpaper32.exe` / `wallpaper64.exe` / `wallpaperui.exe` 及 `desktop_renderer` 标记）在 `frame_evidence`、`frame_window`、`frame_valid` 与 `frame_peak_ms` 中统一排除，不再计入 `cur` / `av` / `lo` / `ft` 分钟曲线与诊断统计，普通前台程序与游戏帧率不受影响。若旧批次被拒收，但另有同一进程、同链和同窗的逐次提交时间，可把硬件时刻、PID、程序名、实测起止、源文件名、链和左开右闭区间内的提交时刻写入 `frame_submission_evidence`。只在原批次无效且身份一致时按 PresentMon 交帧数补读，不补帧时、不修改原表。证据随对应硬件记录过期清理。补证后把相应分钟标成 `ready=false`，按[快速部署](快速部署.md)回填。

近 24 小时的 `fps.sources` 按程序名、进程号和相邻间隔分段。每段保留 `pid` 和有效点数 `sample_count`。从段首起每满一分钟不足 55 点时单列这一分钟，标 `coverage_gap=true`。间隔超过 2.5 秒时分段，空白期不补帧。相邻观测的间隔和单批交帧的计数时长分别判断，后者仍按 0.5 至 2 秒取数。

### 游戏场次与单局帧率

`smooth_history_reader.read_smooth_history()` 的 `game_history.sessions` 从新到旧列出能核实的前台场次，`latest_session`、`previous_session` 保留头两场摘要。读取时把每批的帧时分布解析一次，按场次和耗时档合计帧数后再排序求最低 1%，不另存副本。同一款游戏上次离开前台、下次回到前台相隔不超过 60 分钟，就接在同一场里。逐段往后接，跨进程、重启、日期也照算，其他游戏各自归场。按最后离开前台的时间倒序。七天交界处把旧档和近期的原前台片段接回同一场，重算这一场的实测指标。用机记录里的 System_Hung 表示前台窗口无响应，游戏时长只取与主采集器确认的游戏前台重叠的部分。独立前台窗口无论是否出帧都能确认为非游戏时，只将与 System_Hung 重叠且没有身份冲突的部分计为非游戏，不向窗口两端延伸。程序无响应次数仍按原探测记录统计。锁屏、熄屏、睡眠和真正切走的时段都不计入。近七天按完整场次分批读取。长场在原前台区间之间分段，同场低帧合并耗时分布后再算。实况复用已结束场次时核对程序、进程、各段起止、硬件和补录证据的行版本。仍在采集的尾段和已改动的场次重新读，七天分类用原覆盖、事件和本轮窗口重新统计。分场全部完成后，整机和无响应汇总查询失败时，原查询异常的 game_history 带回已算好的近七天场次和本轮时刻。未进入旧档查询时沿用 budget，未完成分场不交部分列表。更早的时间沿用游戏名单和用机记录索引寻找程序名，每个名称用最近 12 条用机记录找匹配身份，再按确认的程序名查可对照的全部旧时段，逐段核前台和锁屏，分批查硬件，同小时复用已完成的旧档和名单未变的候选索引。实况在同一总时限内并行读七天和旧档，每路复用一次只读数据库连接；旧档至多三路，按场次时长分摊。log/game-frame-sessions/ 按游戏和结束时刻分别保存近七天证据和旧场次。旧场次按游戏、起止、活动片段、前台身份、统计版本和三十天跨界条件核对，真实无帧也保存。frame_evidence 是证据摘要，成功行的 frame_verified_at 是实际核实时间，复用不更新。旧时段先用已确认的进程键过滤前台行，再按原规则关联。用机表只对不同的程序名做大小写匹配，再用原名索引取记录。近七天前台证据最多用总时限的一半且不超过 25 秒，余时供近七天帧记录和整机统计。实况在同一个 PanelReader 内传递 evidence_parts。每轮按原窗口重读前台和使用时段，只为新增进程键查程序身份，按当下游戏目录重新归类。身份和逐段首拍各按最多 256 项分批完成。首拍只复用进程号、程序名、原片段起止和片段覆盖各分钟行版本均未变的判断，含未命中。硬件迟到写入会更新分钟行，边界变化时按新时段取第一条非待定记录。中途失败只保留已完成的批次供下次续读，不上报半份分类。PCConfig 用原分类检查点随结果保存分钟版本齐全的首拍判断，换进程后重新读取前台、使用时段和程序身份，按相同条件核对首拍。旧检查点没有首拍时照常分批读。旧档查候选前先排除浏览器、桌面等浮窗明确不采的程序，未列名的游戏可用当时的浮窗识别记录补入。查候选和核前台各用当时剩余时间的一半，余下时间查帧记录，整个读口的截止时间不变。`sessions_from` 至 `at` 是本次检索范围，取到旧档时下界为两路记录都已开始的时间，未取到旧档时只报近七天。场次列表的 `archive_state` 为 `ok` 表示旧场次查询完成或命中同小时结果，`budget` 表示汇总或旧档未完成（含逐场失败和超时），`failed` 表示旧档定位查询出错。场次列表的 completed_count 含查完但无帧的场次，failed_count 只计已定位但帧查询失败的场次。失败行不写缓存，实况按同一证据沿用旧成功。旧场次定位、读时段或帧记录遇到数据库语句超时或进程超时，在本轮历史内部标记 `_archive_timeout` 供实况沿用一次重试。帧数缺测仍按场次单列。范围内仍可能漏录或没认出游戏。近 24 小时的 `played`、`seconds` 和 `games` 不含更早的场次。

先按程序路径、父进程判断是否需要查交帧证据。只有不管是否出帧都能确定为同一种非游戏状态时，才跳过硬件探测。其余按原始前台区间检查第一拍已确定身份的硬件记录，保留游戏的切换边界。每场的 `start` 和 `end` 是首次、末次前台的 UTC 起止时间。查不到更早的起点时 `start` 为空。`active_spans` 是前台时段去重后的 Unix 秒起止对，`seconds` 只合计这些时段的实际秒数。切走时保留时间轴空白，最低 1% 和卡顿的覆盖只对前台片段核算。场次和头两场摘要里的 `avg_fps` 与单场曲线都须匹配前台身份、进程号和程序名。`fps_source` 说明整场平均的算法，场次的 `fps_basis` 覆盖整场平均和详情曲线的所有来源。例如批次间另有多帧窗口估算时，整场平均仍按批次计算，详情标为混合估算。场次、应用和帧源区间的 `fps_basis` 说明依据，`displayed` 沿用原名表示前台游戏读数，`batch_estimate` 为同批估算，`window_estimate` 为多帧窗口估算，`mixed_estimate` 表示混用了多种口径且含估算。

- 场次有可用批次时，包括有浮窗读数的 RTSS 批次，`fps_source=frames`。只取完整落在前台内的批次，依次按开始、结束、采样时刻排序，与已计入时段重叠的后批整批跳过。用帧数之和 `frame_count` 除以实际时长之和 `covered_seconds` 得到平均帧率。已确认零新增的批次照计时长。
- 没有可用批次、只有前台游戏读数或窗口估算时，`fps_source=instant`，按有效采样值等权平均。这时 `frame_count` 和 `covered_seconds` 都为空。无可用依据时帧率和来源也留空。`sample_count` 只计有帧率的采样点。

新场次带 `frame_stats_version=2`。单场 `frame_points` 每项是 [Unix 秒, 帧率, 分段平均帧率, 瞬时最低 1% 帧率, 末帧耗时 ms, 帧时抖动 ms]。按批次结束时刻升序，无批次使用硬件采样时刻。`frame_step_seconds=1` 是采集节拍。只用进程号、程序名、前台状态均匹配的游戏记录。每个有效批次点附上所在约三秒段的平均，保留实测 0。末帧耗时和抖动各取原记录，缺测不按帧率倒算。

缺一项只将该项留空。离开前台或相邻读数间隔超过 2.5 秒时，以一行五项全空的点断线。每段前台从起点起按完整 60 秒核对，每分钟至少 55 个有效帧率点，实测零帧也计入。不足一分钟的尾段只查间隔。点数不够时保留全部读数，分散漏点在最大间隔内断线。`fps_gaps` 给出 [Unix 秒, 中文说明]，单点拒收用采样时刻，整分钟缺测用分钟起点并报有效点数。配合 `active_spans` 区分切走与缺测。按 `history.at` 回看最近 30 天，跨过左边界的场次另用 `frame_count_30d` 和 `covered_seconds_30d` 表示完整落在窗口内的计数和时长；跨场把各自分子分母相加后再求比。

`fps_points` 保留原分格曲线，每项是 `[Unix 起秒, 本格平均 FPS]`，下一项的起点或本场结束时刻就是本格的终点。目标粒度 `bucket_seconds=3`。批次曲线从每段连续覆盖的起点开始，在最接近三秒的批次边界分格，每格用完整批次的帧数除以覆盖时长，不拆帧。批次曲线每处空缺只在起点给一个 null，含首尾缺段。采样曲线按 Unix 三秒整格分组，首尾裁到各段前台内，段内每个空格都给 null，切走时留一个断点。整场无数据给空数组。最低 1% 与卡顿另按各自的覆盖要求判断。

卡顿计数 `game_events` 须逐段覆盖完整才报数，包括实测零次。无法算出的项给 null，分别查 `fps_reason`、`low_fps_reason`、`game_events_reason`，其中 `frame_history_read_failed` 表示查旧帧记录失败。

### 游戏局内最低 1% 与帧耗时分布

硬件样本的 `measurement_quality.game_frame_histogram` 保存 `start`、`end`（UTC）、`source`（`rtss` 或 `presentmon`）、`frame_count` 和 `seconds`（单调钟实际时长，旧批次用起止时间差）。同一行的 `frame_source` 给出实际 PID、exe 及前台匹配。帧时有效的批次另存 `bins`、`stutter_count`。RTSS 用累计帧数和环游标只读新增值。PresentMon 按连续 QPC（Windows 高精度计数器）逐帧计数，另存 `long_frames`，每项是 `[帧结束时刻的 Unix 秒, 耗时桶的下界微秒]`，无长帧则为 `[]`。旧批次和 RTSS 帧时环没有对应到每帧的时刻。新字段随原硬件分区保留和清理。

没有可用的帧率时查 `measurement_quality.game_frame_reject_reason`。前台名缺失或不匹配记 `foreground_name_missing`、`foreground_name_mismatch`，采样时切换记 `foreground_changed`，等新帧或时间窗不合格记 `waiting_frames`、`frame_interval_out_of_range`。

- `rtss_` 后的 `ring_missing` 表示无可读的环。缺比较起点记 `baseline`，前后身份不同记 `source_changed`。时间间隔不在 (0, 2] 秒内记 `interval_out_of_range`，墙钟和单调钟的间隔相差超过 0.25 秒记 `clock_skew`。计数重置记 `counter_reset`，计数和游标不符记 `cursor_mismatch`。旧记录的 `ring_unstable` 和 `advance_out_of_range` 分别表示两次读取不一致、增量超过环容量。
- 计数可用但缺帧时分布时，批次内记 `timing_reject_reason`。环被覆盖记 `rtss_ring_overwritten`，耗时为零记 `rtss_zero_duration`，低于 100 微秒记 `rtss_duration_below_100us` 或 `presentmon_duration_below_100us`。旧记录遇到这类异常可能整批缺失。
- `presentmon_` 后的 `baseline` 表示新建或切换帧源，`clock_unavailable`、`clock_skew`、`time_out_of_range` 分别表示缺计时频率、时钟间隔不符、批次末帧超出取数时段。交换链缺失或切换记 `chain_missing`、`chain_changed`，帧耗时不合格记 `invalid_duration`，帧时间接不上记 `discontinuous`。

`smooth_history_reader.read_game_efficiency` 按北京时间日窗读取游戏能效。与场均使用同一前台、PID、程序名和批次口径。先排序排除重叠，再保留同次 CPU 封装与 GPU 板卡功率齐全、合计为正的批次。能效为 1000 × 配对帧数之和 ÷ 各批次瓦数乘实测秒数之和，单位帧/千焦耳。实测零帧照计能量，缺数不补。`game_efficiency_basis=paired_counter_seconds` 标明新口径。返回配对帧数、时长、起止时刻和游戏记录缺段。已确认游戏却算不出能效时另附游戏名和原因。

每个桶是 `[下界微秒, 帧数]`，宽 100 微秒，含下界。合并各批次的同桶计数后，`smooth_history_reader.py` 取局内按帧数加权的第 99 百分位耗时再换算 `low_fps`。只纳入完整落在同一已识别游戏前台区间内的批次，逐段判断覆盖，每段两端各允许最多 2 秒采样误差。前台内部有缺口或只有一个未覆盖该段的孤立批次，整场最低 1% 留空。

每场另给 `low_fps_measured` 和 `low_fps_covered_seconds`，把符合上述前台要求的批次合起来按同一算法算最低 1%，时长只加这些批次。已确认零新增帧的批次照计时长，合计没有帧时最低 1% 为空。只有整局 `low_fps` 才能确定 `game_history.low_fps_since`，即最早算出有效整局读数的场次开始日（北京时间 `YYYY-MM-DD`）。首次证据写入后，查询窗前移和采集器重启仍能取到这一天。没有成功局时返回 null。

`fps.apps[].stutter_pct` 统计有逐帧分布的批次中耗时至少 50000 微秒的帧占比，保留两位小数。没有可计帧时留空。桌面壁纸的记录单列，不并入游戏。游戏局内的统计仍要求前台身份吻合。已知游戏保持前台时，单纯键鼠和手柄输入空闲仍算游戏前台；锁屏、熄屏、睡眠继续排除。 Steam 已登记游戏的启动器拉起同安装目录下的渲染程序时，实时和当日历史用原进程记录中的启动器名称和游戏目录确认归属，原帧源 PID／程序名核对照常。

游戏画面卡仍将至少 50 毫秒的长帧按相邻 3 秒格合为一次。计数完整需要连续核对游戏前台身份与帧批次。新 PresentMon 批次用每帧的结束时刻定格。RTSS 和旧 PresentMon 批次没有逐帧绝对时刻，零长帧批次或完整落在同格内的正批次仍能提供覆盖证据。零长帧批次只用落在前台内的部分。跨两格的长帧批次，若两格都有其他批次证实的长帧，归入同一组。若这两格只有这批长帧，前后紧邻的格也没有长帧证据，按原批次起止计一组，不猜具体帧时，不跨统计窗口分摊。无法定格仍保留缺口。两路已确认非游戏的同一进程，用与确认时段重叠的原生前台窗口补足切换边缘，不跨窗口延伸。单次最近帧点仍可提供观察，其本身不证明连续覆盖。

每场的 `game_events` 仍须完整覆盖。`game_events_measured` 只统计可定格或可独立确认一组的批次里出现的卡顿组，不混入瞬时帧点。场次明细的 `game_event_spans` 按时间列出同一批实测组，每项是 `[Unix 起秒, Unix 止秒, 组内最慢一帧的毫秒数]`。同一前台片段中相邻的三秒格合成一组，首尾裁到该片段，表示卡顿落在哪段时间，不表示持续卡死了这么久。实测零组给空数组，没有依据时给 null。`game_events_covered_seconds` 是这些批次在前台内的覆盖总时长。能定格的批次有新帧且没看到长帧才给 0。只有空批时保留观测时长，实测值给 null，即使其他跨格批次有帧也一样。整场计数按时间覆盖判断，空批也能覆盖时间，因此整场 0 不能证明有帧可判。缺段补齐后可能新增一组，也可能把两组合成一组。两项实测各自没有覆盖时，值和时长都给 null。近七天每次读历史都按当时已入库、已确认前台归属的批次重算，场次列表和最近两场摘要共用这次结果。

滚动窗口的 `summary.game_event_gaps` 是 `{start,end,reason}` 列表，起止用 Unix 秒。`foreground_recording_missing` 表示两路前台都没记，`foreground_identity_unconfirmed` 仅表示有前台身份记录且确实无法判断是否为游戏，`foreground_recording_pending` 表示实时前台证据已确认仍等封段，`foreground_evidence_discontinuous` 表示前台来源未接成连续的游戏归属证据，`rtss_frame_timing_unavailable` 表示 RTSS 有长帧批次且无法确定所属计数格，`legacy_frame_timing_unavailable` 表示旧 PresentMon 有长帧批次且无法确定所属计数格，`frame_coverage_missing` 表示已确认游戏前台但缺连续帧批次，`game_count_boundary_unconfirmed` 表示起始计数格可能接着上一格的同次卡顿。`game_uncovered_spans` 仅描述前台录制缺口。

### 卡顿历史里的程序无响应

PCConfig 通过 `smooth_history_reader.read_smooth_history()` 一次读取滚动 24 小时和最近七个北京时间自然日。程序无响应按原事件起点计数，读取 `fact_process_activity.is_not_responding=1`，沿用相邻同进程合并及暂离、锁屏、熄屏、睡眠的排除口径。

交互会话的原活动慢通道每三秒查一次可见顶层窗口。在本次 UTC 时段内查遍、确认所有无响应窗口所属进程后，才将该次成功回执与无响应进程同事务写入 `fact_window_hang_probe` 和活动表。没有 CPU 或 I/O 活动的无响应进程也写入。成功查遍且没有无响应时，只有回执也能证明这次没有事件。探测到点时若上次扫描仍忙，在后续硬件采样时重试，等到实际启动才推进期限。同一三秒 UTC 时段最多启动一次，按实际活动样本所在时段记账，错过的旧时段仍留缺。完成时间、样本时间和缺测原因随原 `PendingTelemetry` 写入或补写。旧队列仍可读。现有活动维护清理 14 天前的回执，保留期覆盖滚动 24 小时和七日统计。

`hang_complete` 只在非空窗口的每一段适用时段都有已经入库、且在查询截止前完成的有效探测时为真。回执与无响应样本按所属三秒 UTC 时段是否与适用时段重叠判定，不因采样时刻落在同格内的暂离边沿而整格丢弃；全格都在排除时段内的探测不推进 `program_sampled_at`。采样之间短到没被 Windows 探测观察到的异常不在此统计口径内。旧活动行保留已观察次数和最后一批有效样本，新回执可提供更近的 `program_sampled_at`。采集心跳、旧活动行和本机待写队列不补覆盖。旧库启动新版采集器时自动建回执表，读口也兼容表不存在与回执读取失败。

`summary.hang_event_gaps` 给适用时段中缺证据的 `{start,end,reason}` 列表，时间为 Unix 秒。`probe_not_committed` 表示该段缺已完成并入库的适用回执，含旧窗、漏轮和尚未写入。`window_scan_failed` 是 Win32 枚举或窗口属主读取失败。`probe_expired` 是探测跨出应采时段。`process_identity_unconfirmed` 是已查到的窗口无法对应到同一进程实例并写入。`probe_read_failed` 是回执读失败、旧观察仍可读。遇到缺段按 UTC 的 `slot_at` 查回执，结合原活动通道、待写队列和入库日志核原因。

## 运行依赖与恢复

- 运行环境由 `setup_runtime.ps1` 准备，入口使用项目 `.venv\Scripts\pythonw.exe`。保持引擎单实例，不从全局 Python 混入其他工具依赖。
- `telemetry_watchdog.ps1` 依据精确进程/容器身份和新鲜心跳有界恢复；先给唤醒留宽限，停止旧实例后才替换。任务定义归 PCConfig 的 `Install-TimeAuditRuntimeWatchdog.ps1`，日志在 `telemetry_watchdog.log`。
- LibreHardwareMonitor 是独立运行任务，硬件 worker 仅读其本机 HTTP 接口。一次轮询失败保留最后一次成功采样和源时刻，仍用既有 5 秒时效判断；无成功采样或已到期即留空。下一次成功读回缺字段时，该字段留空。守护重启已登记的传感器任务时先等旧 Windows 实例退出；受理启动后仍以传感器端点重新可读为准。旧实例迟迟未退出、启动未受理、端点未恢复分别记入原守护日志；PresentMon 回退由项目管理；RTSS 共享内存只读且不由本项目启停。单有 RTSS 映射不触发 PresentMon。已识别的前台游戏独立于 GPU 渲染门槛和 RTSS 新鲜度启动同一份 PresentMon。
- `net_connections()` 在可重启的无状态子进程里运行，避免原生崩溃带走主采集器；`log/python_fatal.log` 保留不含业务正文的栈，主进程启动时写北京时间和 PID，超过 5 MiB 则换新活动文件，旧记录按时间和 PID 保留。诊断只结合对应启动标记之后、进程退出前的记录；Windows 已处理异常也可能被记录，不能仅凭 fatal 标题判断崩溃。保留文件不自动删除，总占用未设上限。启动时闭合未结束前台会话，按墙上时间预建分区。
- 逐进程明细 `fact_process_activity` 保留 60 天，另存长期小时/北京时间日汇总；资源看板通过混合查询继续读取历史统计。首次部署先回填、更新看板，再启用清理，见 [PROCESS_ACTIVITY_RETENTION.md](PROCESS_ACTIVITY_RETENTION.md)。
- 其他事实表仍使用 `RETENTION_DAYS=1200`；该常量设为 0 只关闭这些表的清理。activity 的启用开关独立，按真实分区上界退役整周，不用旧容量估算承诺磁盘永远够用。

[容器定义](docker-compose.yml)管理 `audit-postgres`、`audit-ingester`、`audit-grafana`。默认 PostgreSQL 宿主端口 45432、库 time_audit，Grafana 宿主端口 43000；数据目录与版本由该文件维护，不在说明中另存机器快照。数据库口令从 `TIMEAUDIT_DB_PASSWORD` 注入，不写 Git、日志或命令行；宿主端口可用 `TIMEAUDIT_DB_HOST_PORT` 配置。

看门狗按 UTC 算心跳、启动宽限和用电更新间隔，等待进程退出和传感器启动用单调计时。Grafana 本机看板和 PostgreSQL 会话时区保持 `Asia/Shanghai`，否则按本地日界计算的功耗看板会偏移。面板与 provisioning 必须使用同一已登记数据源 UID，恢复不引入已退役数据源。性能参数、共享内存和固定镜像版本以 compose 为准，恢复步骤见 [快速部署](快速部署.md)。

跨项目读取入口见 [个人活动接口](PERSONAL_ACTIVITY_READER.md)和[诊断摘要](TIMEAUDIT_DIAGNOSTIC_SUMMARY_CONTRACT.md)；诊断操作见 [DIAGNOSTICS_OPERATIONS.md](DIAGNOSTICS_OPERATIONS.md)。
