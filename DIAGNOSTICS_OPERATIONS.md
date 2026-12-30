# Diagnostic reliability and recovery

## 卡顿留现场与 USB 掉线

卡顿、掉帧或闪退时按 **Ctrl+Win+B**。现有 TimeAudit.ahk 在后台启动一次导出，不弹窗、不抢焦点，按住不重复，3 秒内连按只记一次。按键时刻往前取 2 分钟，写入项目的 `log/stutter-blackbox/stutter-*.json`，文件名用 UTC。每次保存清理到最新 30 份。快照含前台窗口标题，只留本机。

在项目根目录使用项目的 Python 环境。

```powershell
.\.venv\Scripts\python.exe -B -m diagnostics.stutter_blackbox --window-seconds 120
.\.venv\Scripts\python.exe -B -m diagnostics.stutter_blackbox --latest
.\.venv\Scripts\python.exe -B -m diagnostics.usb_topology_diag
.\.venv\Scripts\python.exe -B -m diagnostics.usb_topology_diag --json
```

第一条立即存一份，第二条只读最新一份。可用 `--output-dir` 指定测试目录。快捷键先保存已入库的记录，硬件末拍落后超过 4 秒时，最多等 3 分钟补读原时段一次。`pending` 另存导出时尚在排队的本机采样，和补写后入库的记录可能重叠，按时间对照，不重复计算。数据库整窗无记录时命令返回 1，文件仍保留。先看 `coverage` 的首尾时间、最大间隔和末尾缺秒，再对照硬件、进程、前台窗口和无响应记录。窗口起点最多往前找一天，仍未闭合的标 `open_at_read`。无响应按进程记录，`unverified_slots_utc` 列出没有成功回执的完整 3 秒段。缺测用 `null`，整路缺失见 `missing`。整卡显存来自硬件监视器，旧拍只查进程显存，不把各进程相加当整卡。显卡总线读失败或缓存过期时查 `measurement_quality.pcie_reason`，修复前已写入的零无法追溯区分。

后两条分别给中文摘要和完整设备树。命令只读当前设备和端口，不重启集线器、不改驱动。按主控的 PCI 位置和集线器端口找设备，核对 `ConfigManagerErrorCode`、端口状态和降速提示。电流是设备配置声明的上限，实际供电和实时带宽仍需另查。共用主控只提示排查方向。

## Owner boundaries and ordinary use

TimeAudit owns collection, time-state semantics, historical aggregates, shared
health and its database backups, and also the native memory evidence (memory
blackbox), freeze capture, current machine counters, bounded Windows events and
the combined diagnosis. The code for the latter group stays in PCConfig (the
`E:\PCConfig\tools` entries below and `freeze_capture.py`, `wait_chain.py`,
`live_kernel_dump.py` in `E:\PCConfig\tools\remote-computer-mcp`); see
`AGENTS.md` for the full boundary. PCConfig installs the tasks. The
`timeaudit-diagnostics` skill routes requests and explains evidence; it does not
become another collector. Network publication, ports and firewall policies are
outside this change and remain unchanged.

```powershell
# Use PowerShell 7.5 or later for the combined read-only diagnosis.
# A recent responsiveness incident.
& E:\PCConfig\tools\Get-ComputerStutterDiagnostic.ps1 -Minutes 15 -Json
# For an older incident, replace both timestamps with the requested bounds.
& E:\PCConfig\tools\Get-ComputerStutterDiagnostic.ps1 -AfterUtc '2026-12-20T14:00:00+08:00' -UntilUtc '2026-12-20T14:15:00+08:00' -SkipLive -Json
# Check the span of closed memory logs only. This does not assess gaps in the incident window.
& E:\PCConfig\tools\Get-MemoryFreezeEvidence.ps1 -CoverageOnly -Json
& E:\Projects\Tools\TimeAudit\.venv\Scripts\python.exe -B E:\Projects\Tools\TimeAudit\timeaudit_health.py
# Optional two-second observation of the exact main collector and children.
& E:\Projects\Tools\TimeAudit\.venv\Scripts\python.exe -B E:\Projects\Tools\TimeAudit\timeaudit_health.py --include-overhead
```

An unavailable or partial source is missing evidence, not a normal result. A
threshold, application crash, storage reset or large memory pool is a candidate,
not a proved cause. Native memory committed bytes and commit limit are paired at
the same sample time. Retained rolling span, discontinuous prior-session tails
and actual queried coverage must remain separate. An open BLG segment is not
read. The native reader aggregates inside Windows PowerShell before returning
JSON, so compatibility-remoting object conversion cannot corrupt interpretation.

The GUI status entry, AI health entry and watchdog acceptance use the same
health provider. The watchdog launches its bounded health probe at Normal
priority when the launcher is running at a lower priority. This keeps the
probe from inheriting the scheduled task's background priority under CPU load.
Disk priority stays unchanged. The 20-second watchdog probe starts Grafana and
database checks alongside the heartbeat reads. If another check stalls, the
watchdog still reports `unavailable` / `health_timeout`. It keeps each completed
database or Grafana result with its own `at` time, so a database age describes
that observation, not the later timeout. Without a new Grafana result, the
previous result retains its original time.
Full health runs the blackbox's coverage-only read in native Windows PowerShell
to keep the 15-second probe usable under CPU load.
`--core-only` deliberately excludes backup/blackbox/previous
watchdog outcome; it cannot recursively validate itself. Exit 2 denotes a valid
unavailable/degraded diagnostic result. A recent heartbeat does not establish
successful activity persistence. The last watchdog outcome is separate evidence.

The database check reads the latest hardware sample with the collector's local
PostgreSQL connection settings. Without the driver or connection settings it
uses the original Docker query. Both reads are read-only and have the same
five-second budget. The direct probe includes closing the connection in that
budget and terminates its own connection on failure or cancellation.
The watchdog receipt records the database status, observed
age in seconds when available, and a fixed reason code when applicable.
`stale` means a sample was observed outside the 0–15 second range.
`unavailable` means the check could not obtain usable evidence.

The watchdog looks up its three temporary restart tasks by exact name in the
Task Scheduler root folder. Only a confirmed missing task skips the usual
state check. If the lookup fails, the original cleanup path still runs.

If the old launcher exits between discovery and the stop request, the watchdog
checks for another process running the same script within the original timeout.
The collector's temporary restart task uses priority 4 so the launcher
already runs at normal priority under load. Check Task Scheduler events 200
and 201 for time spent in the launcher before Python starts. The collector
also restores normal CPU and disk I/O priority before sensor setup.
When all TrafficMonitor fields show -- together, check the age of the local
sample (3.5 seconds maximum) and the hardware_gap entries in telemetry.log.

The first process check after a `main.py` relaunch records a candidate PID or an
unconfirmed launch. For a collector handoff, compare the `START` marker in
`log/python_fatal.log` with the last and first committed hardware timestamps and
their `collector_instance_id` in `fact_system_hardware`. Check AHK activity for
the same interval independently.

`process_lifecycle` checks the scanner thread, writer task, completed Windows
process scans and the time spent trying to commit a pending START or EXIT. A
quiet scan with no changes still makes progress. After 60 seconds without scan
progress or with an uncommitted event, the lifecycle check degrades and the main
heartbeat stops renewing. The existing watchdog can then recover the exact
collector after its normal grace and PostgreSQL readiness checks. The separate
`log/lifecycle_health.json` receipt expires if the collector stops reporting.
Recovery replays saved lifecycle batches. Events never sampled or lost before
the next spill cannot be reconstructed from the collector.

The existing watchdog also restores the Docker dependencies before checking
collectors. If Docker Desktop has exited, it invokes the existing registered
`TimeAudit_AutoStart` task if it is enabled and idle, and checks
readiness on the next minute's cycle. This preserves the registered interactive
startup context instead of duplicating it in an ad hoc process. While Desktop
is still present, consecutive failed engine API checks count toward a ten-minute
outage even when `docker desktop status --format json` cannot be read. A known
start, stop in progress, pause, healthy engine, or a gap of ten minutes without
an observation clears that window.
A stopped engine with the recent Docker Linux/WSL fatal `layer not mounted`
event can use the same official `desktop restart --timeout 110` on its first
confirmed stopped probe. The watchdog only reads the tail of Docker's current
and previous backend logs for this event. Ordinary container cleanup warnings
during startup and unreadable Desktop status never qualify for a fast restart.
Other outages need ten continuous minutes. Either restart is bounded to 120 seconds.
The watchdog reserves those 120 seconds plus three minutes for startup before
considering fallback. Before stopping any processes it rechecks the engine API;
an unreadable Desktop status still counts if the API fails again. A known
transition resets the outage window. The fallback stops only
`Docker Desktop.exe`, `com.docker.backend.exe`, `com.docker.build.exe` and
`docker-desktop.exe` whose executable paths are inside the Docker installation
directory, then invokes the existing `TimeAudit_AutoStart` task. If Desktop
has already exited, only the task is invoked. A disabled, running or missing autostart
task defers recovery. Each incident gets at most one restart and one fallback.
A successful API probe resets the attempt counter and closes open incidents.
`log/docker_engine_recovery.json` keeps the latest 12 fault/recovery pairs across
reboots and the existing `telemetry_watchdog.log` records each observed
transition. The owner can see the retained times under 实况 → 自动任务 → 时间记录守护.
Process identity is checked again using a live process handle. Children that
exit naturally do not abort bootstrap.
Existing stopped PostgreSQL and Grafana containers are started
without recreating containers, volumes or data. Grafana's local `/api/health`
must report its database `ok`; a running Grafana that still fails after a grace
period can be restarted individually. Docker commands have bounded waits, and
an unconfirmed mutation is inspected on the next cycle. The ingester waits
for a responding engine and PostgreSQL endpoint before it checks its container.
Only a successful Docker inspection reporting `Running=false` triggers immediate
recovery. When inspection times out or returns no usable state, the watchdog
logs the unknown state and checks the same heartbeat as for a running container.
A missing or stale heartbeat (older than 45 seconds) must still be missing or
stale after the 15-second resume grace period to trigger recovery on this path.
After a restart, a fresh heartbeat with unknown container state leaves recovery
unconfirmed until the next check.
Shared health includes Grafana, so collectors alone cannot make the service
healthy. Public HTTPS reachability is a separate tunnel/publication check.
Recovery does not reconstruct telemetry that was never collected.

After Windows login, the existing TimeAudit startup launches the native
collector before waiting for Docker or PostgreSQL. With a responsive database,
hardware, available frame readings and process snapshots go straight to the
existing writers without temporary sample files. At startup, during a database
failure or when a fifth sample would wait for confirmation, the collector saves
new and unconfirmed samples in `E:\Data\TimeAudit\PendingTelemetry`. An
orderly shutdown saves unconfirmed samples as well. A forced stop can lose up
to four ordinary direct writes and any unsaved startup counters. A database
step that hangs, including transaction cleanup, triggers a reconnect after 15
seconds.

Pending file writes, reads and removals use the existing worker pool. Startup
counters reserve their queue positions and flush one at a time in the
background. The first full hardware tick also starts the process baseline.
Other producers wait for their own file to be flushed and renamed. The database writer
normally follows queue order even when files finish out of order, and waits for an
in-flight save before removing a committed head. A blocked process, window
or lifecycle file no longer occupies the hardware loop. A slow hardware file
can still cause missed slots. A file still being written is not a saved sample.

Only a process activity or window context write timeout triggers priority
hardware replay on reconnect. The writer considers up to 32 hardware or
unclassified entries, one at a time. It stops taking new candidates after two
seconds or at an unfinished save, then retries the original queue head. Hardware
success alone does not clear the database failure.

If a published pending file is confirmed malformed or lacks a required field,
the collector renames it in place to `*.json.<unique-id>.corrupt` without
changing its contents, removes it from replay and logs a sampling gap. I/O
errors, including sharing violations and failed renames, leave the entry queued
for retry.

While hardware sampling is active, the existing jitter thread checks once a
second for a sample interval over five seconds. At most one `hardware_gap` line
per interval in `telemetry.log` gives UTC, seconds since the last sample began,
and up to four main thread functions and line numbers, innermost first.
This snapshot cannot time individual calls. A paused observer can miss a gap.

The collector uses Normal Windows priority for scanning processes, writing
the pending queue, and publishing to the database. Only the synchronous live
sample and the sensor reader threads for PDH, LibreHardwareMonitor, and ping
run one thread priority level higher. The LibreHardwareMonitor provider runs
at Normal so it can answer its local HTTP requests under CPU load. Partition
warmup still runs on schedule. Retention and summary work wait in the existing
maintenance task while the latest CPU sample is at or above 95%.

Screen-time ingest, hardware schema initialization and retention check the
catalog before altering existing tables. Already prepared partitions are reused.
When a schema update, partition creation or retirement needs an exclusive lock,
it retries through the existing path if a backup reader holds a conflicting lock.

During a continuous outage the collector can save up to 4,800 records per hour
at the normal cadence. Each activity record contains all rows from its snapshot,
so storage use varies with running processes. The collector keeps the only
local copy until its fact write succeeds, then removes it. Replays preserve the
original timestamp and use existing fact keys. A separate, short-lived receipt
lets the watchdog recognize an active backfill while the ordinary database
heartbeat still reflects fresh database writes.

After the 45-second wait and successful SELECT 1, the watchdog rechecks
the ordinary heartbeat. If still stale, a fresh, healthy lifecycle receipt
allows deferral for backfill that started during the wait. With an open
write failure from this collector, the same lifecycle check and new local
hardware and activity samples also defer replacement. Both must be sampled
during the wait or query and meet their usual 15- and 30-second age limits.
Local capture leaves the database health warning in place.

Docker readiness uses `version --format {{.Server.Version}}`. `docker info`
enumerates every CLI plugin even with a server-only format; slow plugin metadata
must not be reported as a Docker API timeout or block dependency recovery.

The activity reader reports Docker launch errors and host-side deadline expiry
as `docker_unavailable` at stage `docker_exec`. Its budget of up to 25 seconds
covers starting the command and waiting for it to return. A PostgreSQL statement
timeout reported by psql is `query_timeout` (SQLSTATE `57014`). The activity
reader splits time windows only for statement timeout or oversized output.
The legacy PCConfig stutter panel shares this transport and can publish its last
successful result with the latest error on both `stutters` and `summary`.
The classified smoothness reader shares its query budget between game evidence
and PostgreSQL history. Program hang coverage uses committed three-second probe
receipts from the activity lane. A queue entry or a recent process sample alone
cannot confirm coverage. Check fact_window_hang_probe by slot_at for the reported
gap and compare the activity queue and publisher logs if the row is missing.
Hang events retain their original rows, with legacy observations available if
the receipt table is absent or its read fails. See the architecture document for
the gap reasons. The native TimeAudit diagnostic summary makes its own read. A fresh AHK heartbeat can coexist with a stopped
database and unconsumed activity segments. After engine recovery, verify
database timestamps and the ingester backlog separately from collector heartbeats.

Docker log directory metadata can lag behind file contents: a zero length or
old modification time from `Get-ChildItem` does not prove logging stopped.
Read the incident window directly with `Get-Content`/`Select-String`, and if
necessary compare metadata from a read-only file handle. In this incident, the
backend recorded a `StartupApproved\Run` registry watcher deletion error,
followed by its own Stop sequence and `ExitBadState`. Repeated idle event-stream
client cancellations/EOF are not evidence that Resource Saver triggered that stop.

Autostart keeps an existing exact `TimeAudit.ahk` process; unhealthy activity
capture remains the watchdog's responsibility. Bootstrap uses Compose
`up -d --no-recreate`: it starts or supplies missing services, but does not
apply configuration changes by replacing existing containers. Maintenance must
explicitly deploy a configuration change. Grafana now uses host port 43000;
53000 was inside a Windows excluded dynamic range and caused a real bind
failure. All local health, backup/restore defaults and the registered tunnel
origin must agree when this port changes.

### Database container memory and recovery

The existing nightly check runs `timeaudit_health.py` and flags anomalies in the
`docker_memory` component. It checks PostgreSQL's live shared buffers and cgroup
cap against the Compose settings, and reads cgroup current usage, peak since
container creation, and OOM counters for PostgreSQL, Grafana and the ingester.
The warning levels for current usage excluding inactive file pages are 3 GiB,
768 MiB and 192 MiB, respectively. The database warning leaves room above its
1 GiB cache for queries and maintenance. The sidecar levels are several times
their observed usage and allow larger results and delayed batches to finish.
Peak usage includes file cache. A high peak alone calls for inspecting the
memory breakdown. When changing the database settings, update the expected
values in `timeaudit_health.py` with the same change. The watchdog's core health
keeps checking collection and service readiness.

For a planned database-only recreation, first record the current database
mount, Windows collector identities, and the newest hardware, process and AHK
facts. Confirm the Grafana health and the existing live readers before the change.
After `docker exec audit-postgres pg_isready -U leyang -d time_audit` succeeds,
read `SHOW shared_buffers` and `docker inspect --format '{{.HostConfig.Memory}}' audit-postgres`.
Verify the same collector identities, advancing heartbeats, empty/draining
backlogs, and facts with original timestamps inside the outage interval.
Compare the same time-bounded hardware and process/usage queries before and
after the rollout once the cache is warm.

Hardware including available FPS, and process snapshots are retried from
`PendingTelemetry`. AHK activity survives in local CSV segments until a successful
ingest transaction. Process lifecycle events normally retry in memory. When
the pool disconnects, the oldest event waits five seconds, or a saved batch
is still pending, the collector saves unconfirmed events once per second in
`PendingTelemetry\lifecycle`. Count these files separately from the hardware
and activity backlog. The writer replays oldest first, committing up to 128
events at a time in queue order and deleting a file only after all its events
commit. Before replacing a collector, check both
the actual START and EXIT timestamps and outstanding batches. A restart can
still lose events from the last few seconds. Native foreground changes go
to local pending files even while the database is offline. The opening and
closing timestamps survive replay. A slow foreground file can delay the next
window observation. AHK activity samples continue independently.

## Measurement semantics

A scheduled hardware slot is consumed only after its monotonic deadline. Early
wakeups yield again; slow work skips missed slots rather than chasing a backlog.
The Windows mutex must be successfully created and acquired as a singleton;
creation failure does not authorize a second collector.

CPU package temperature/power and GPU core-hotspot fields contain real, fresh
sensor readings or NULL. ACPI zones, memory-junction temperatures, CPU-load
formulae and core-temperature offsets are not substitutes. Missing disk/paging
or frequency counters are NULL; a real zero remains zero. Cached sources expire.

New hardware rows include additive `measurement_quality` (contract 2),
`collector_instance_id` and `collector_sample_seq`. Old rows are not rewritten.
Legacy provenance and missing readings remain visible in aggregate output.
RTSS and PresentMon `current_fps` store the last interval's reciprocal only for
raw frame-time validation. Use `public.frame_rate` for FPS. New foreground game
samples carry `measurement_quality.game_displayed_fps` from the collector's
submission batch. Zero is a measured count. JSON null marks warm-up or a gap.
For old recordings, use validated counts or independent submissions for the
same interval. Older display-time readings can miss generated frames. FPS
lifecycle distinguishes active, gated idle, starting, waiting and source failure.

Historical observer metrics cover the main collector only. Their CPU unit is
100 percent per logical processor. Optional live overhead includes that exact
collector's children, but excludes standalone sensors, the Docker ingester and
native recorder. Summed process RSS includes shared pages and is not unique RAM.

## 已知问题

### 游戏左上角监控

所有游戏共用主采集器的透明浮窗。RTSS 继续采集，Global 的 [OSD] EnableOSD=0 关闭游戏内绘制。Ctrl+Shift+1 显示、Ctrl+Shift+2 隐藏，仍由 RTSS HotkeyHandler 切换 GameMonitor.ovl 和空白布局。TimeAudit 只读显示状态，不注册第二组快捷键。原生帧正常或缺失都走同一个浮窗，切走或主动隐藏时撤下，无需另开 DesktopOverlayHost 或第二个 PresentMon。

FPS 用同一前台游戏最近约一秒的交帧数除以实际秒数，插帧也计入。优先用 RTSS，备用的 PresentMon 只数同一交换链的提交，不能按显示时刻去重。零新增帧显示 0，缺测显示 --。这项统计不能判断画面内容是否重复，也不代表串流接收端的帧率。

精修版浮窗左上方是薄荷绿大号 FPS、图形接口和时钟。时钟从 UTC 加 8 小时显示为 HH:mm:ss，切换系统时区不影响读数。下方显卡和显存用绿色标签，CPU 和内存用浅紫蓝。显卡和 CPU 的温度在前，占用条在百分比下方，随后是频率和功耗。显存和内存的占用条在 MB 数字下方，按本机 NVIDIA 总显存 32607 MiB 和 Windows 可见内存 63092 MiB 计算。硬件变动时更新 game_overlay_window.py 的 `_CAPACITY_MB`。浮窗依赖宿主 requirements.txt 中的 Pillow。

排查时先核前台游戏的进程号、帧来源和新鲜度。检查 RTSSOverlayEditor 文字槽是否包含 FPS，再看 MAHMSharedMemory 中 MSI Afterburner 的实时硬件读数。空白布局不显示。部分独占全屏可能遮住桌面浮窗。OBS 只抓游戏时可能录不到浮窗，需要录入监控时使用显示器采集。验默认显示要看首次按键前的画面，另验隐藏和再显示。本人游戏中只读检查。

### 重启后硬件有读数，卡顿仍缺帧

Windows 重启后，主采集器可能已经恢复入库，RTSS 共享内存却还没有动态壁纸或前台程序的有效帧。Wallpaper Engine 的高优先级服务可以在登录前启动，壁纸渲染进程在用户登录后由服务启动，可能早于同一会话的 RTSS 及其 64 位挂钩加载器。排查时对照三个进程的启动时刻和 Windows 会话，再查壁纸的 RTSS 配置与实际加载模块。现有 RTSS 登录任务需要交互会话。把它改成开机时以 SYSTEM 运行，会留在隔离的会话 0，TimeAudit 在用户会话内使用的 RTSS 共享内存仍得不到壁纸帧。

用 `timeaudit_health.py` 查 `components.database`，再用 `timeaudit_diagnostic_summary.py --after-utc … --until-utc …` 对比同一时段的活动秒数、硬件行数和有效帧数。长窗超时可按小时查。已识别的前台游戏在 RTSS 正常或 GPU 负载低时也运行现有 PresentMon。浮窗、机箱副屏、存档和实况读口共用硬件采集器同一批帧率。对照时按 game_frame_histogram.end 找同一拍，核对进程、来源、帧数和 seconds。帧时分布缺失不代表交帧数也缺失。原始帧时和逐帧分布仍优先取匹配前台游戏的 RTSS。其他程序沿用 GPU 渲染门槛及其后的短暂保活期。`gated_idle` 只说明采集门控，`waiting_frames` 表示等不到前台帧。

确认壁纸暂停且前台无画面更新的时段没有帧可测。发现壁纸仍有 GPU 活动而没有挂钩时，检查 RTSS 共享内存的壁纸条目，并将这段列为疑似漏采。无法确定有没有出帧的时段保留未知；重启主采集器不能补回已缺的帧。

主机的 `TimeAudit_WallpaperAfterRTSS` 任务在本人登录约一分钟后运行，沿用隐藏启动器跳过 AI 子会话。加载器启动可能比共享内存可读早几分钟。任务最多再等七分钟，每两秒检查同会话的 RTSS 共享内存。数据头有效、RTSS 自己的 64 位加载器已运行时，主屏右下角提示一次「RTSS 已就绪，可以开游戏了」，带上显示和隐藏快捷键，五秒后自动消失，不抢焦点。提示不等壁纸运行，不拦截游戏启动。已提前打开的游戏如果仍无监控，保存进度后重开游戏。

RTSS 和 MSI Afterburner 会自行重建原厂登录任务。检查开始和等待期间，只把同一会话内优先级为 `BelowNormal` 的 RTSS、RTSSHooksLoader64、MSIAfterburner 进程调到 `Normal`，包括稍晚启动的加载器。进程退出或权限不足时照常检查就绪状态，不改原厂任务。

保留 Wallpaper Engine 的高优先级服务和播放设置。RTSS 就绪后，如果当前会话没有壁纸进程，且壁纸服务设为手动并已停止，正常结束检查，保留就绪提示。其他情况下等壁纸和 RTSS 都就绪后检查当前壁纸 PID。已有条目就退出，暂停时也不重开。没有条目才用 `wallpaper64.exe -silent` 重开一次，桌面可能短暂闪一下。等到超时仍未就绪就保留原壁纸，任务返回失败。

执行脚本为 [Restart-WallpaperAfterRTSS.ps1](Restart-WallpaperAfterRTSS.ps1)，本机任务使用 `E:/Data/TimeAudit/Restart-WallpaperAfterRTSS.ps1` 的部署副本。重建时将脚本复制到该处，沿用登录用户、1 分钟延迟和提权交互运行条件，执行上限设为 8 分钟，通过既有 `Invoke-PowerShellHidden.vbs` 启动并传入壁纸程序的绝对路径。停用时禁用该任务即可。

下次自然重启后，对照任务结果和进程时间线，确认原本已接上的壁纸没有被任务重开，未接上的只在 RTSS 就绪后重开一次。查运行中的壁纸是否加载 `RTSSHooks64.dll`，播放时是否写入当前 PID 的有效帧。任务成功本身不能证明已经有帧。任务失败或壁纸仍未被挂钩，电脑页「卡顿」可能继续缺数。单独重启壁纸服务不会替换已经运行的壁纸进程。

## Time-state persistence

TimeAudit.ahk restores normal CPU, disk I/O and memory priorities on startup.
Each serialized capture schedules the next sample two seconds from its start.
Slow writes consume that wait. Missed samples are never replayed.

Time-state intervals are UTC. Idle starts at the first qualifying sample.
The two-minute wait and any audio exemption retain their observed states.
Timer delay or clock discontinuity becomes
`System_CollectionGap`; only a Windows suspend notification establishes sleep.
Lock, display-off and idle remain distinct states. State mutations are serialized.
Windows lock and unlock notifications trigger immediate sampling outside sleep.
The activity log records whole seconds. A lock and unlock within the same
second cannot form a positive-duration lock row. The local AHK heartbeat
keeps each start in `lock_starts_utc` until 15 seconds after unlock, so the foreground
collector can close a window at the first intervening lock even after unlock.
It opens the next interval only when it observes a foreground window again.

The activity writer publishes immutable UTF-8 CSV segments by writing a temporary
file, flushing it, then atomically renaming to `buffer.csv.ahk.*.processing`.
The existing ingester accepts this pattern and removes a file only after its
transaction commits. Content-based deduplication protects replay.

A failed write retains its bounded pending queue and does not advance the
committed watermark. At the queue limit, detailed events become an explicit
unknown interval, not falsely attributed application use. `ahk_health.json`
reports pending events, write/overflow/capture/clock failures and publication
counts. There is no zero-loss promise: abrupt power loss can lose the current
unsealed interval, and a physically unwritable disk cannot durably retain RAM.
Normal active intervals seal at most about 30 seconds apart or on a transition.

## Anomaly consumer reliability

`timeaudit:pcconfig-hardware-anomaly.v2` uses qualifying consecutive observations
at most 2.5 seconds apart and measured elapsed time, not scattered sample counts.
A fixed 31-second lookbehind preserves a run crossing the cursor boundary;
reported counts and first/last timestamps stay in the requested window.
The aggregate query is read-only with server statement/lock and client budgets.
Malformed fields, non-finite numbers and unexpected payloads fail closed.

PCConfig durably records `pending_projection_refresh` before a downstream
configuration recheck. A failed or interrupted effect remains pending after
advancing the consumed-data cursor. It retries even when no new source window
exists. Legacy cursor profiles migrate; no anomaly directly changes hardware.

## Database backups and independent verification

`backup_db.ps1` retains its existing scheduled-task interface and calls the
project's qualified Python runtime. A binary export goes to a unique `.partial`
file, is flushed, checked as a PostgreSQL custom archive, listed and SHA-256
hashed before becoming a completed `.dump` with an atomic `.dump.json` manifest.
The export uses zlib level 1 and the same `pg_restore` format. The container limits
`pg_dump` to 90 minutes. Before export, `docker top` checks for another dump.
This check and the image lookup retry transient Docker errors up to twice, with
30 seconds per attempt. A running dump or an unreadable process list still
blocks export (`export_overlap_check`). The export itself is never retried.
Failed exports never replace a completed archive. Retention keeps the latest two
completed archives and removes only eligible old, verified pairs. Unverified
historical originals are preserved rather than silently classified as disposable.
The PostgreSQL archive is one backup unit. If space or another file error prevents
this export from completing, it reports failure and exits nonzero. The existing
daily entrypoint still runs Grafana independently and records both outcomes.
Backup outcome requirement (2026-11-23 10:47 Beijing): “某几个文件导致的备份问题不属于失败，属于大部分成功，定义改变”。

Failures report the specific `reason`, `stage`, child `exit_code` and bounded
`error_summary`; the daily receipt retains the same diagnostic under
`database_backup.failure`. Command stderr is summarized with known credential
values and explicit credential fields removed; successful output and archive
catalogs are never logged. If candidate cleanup also fails, the original error
remains primary and `cleanup_failure` records the cleanup problem separately.

```powershell
# Read verification, or explicitly record integrity metadata.
& .\.venv\Scripts\python.exe -B .\timeaudit_backup.py verify
& .\.venv\Scripts\python.exe -B .\timeaudit_backup.py verify --record
# Explicit recovery drill, NOT part of ordinary health diagnosis.
& .\.venv\Scripts\python.exe -B .\timeaudit_backup.py restore-check
& .\.venv\Scripts\python.exe -B .\timeaudit_backup.py restore-status
& .\.venv\Scripts\python.exe -B .\timeaudit_backup.py finish-restore
```

Restore checks use the already-installed immutable PostgreSQL image, no network,
no published ports, a read-only archive mount and an independent disposable
database. They never import into `audit-postgres`. A container-local completion
record survives loss of the initiating client. The journal serializes start and
finish; ownership labels are checked before cleanup. The worker has a bounded
execution time. `running`/`starting` is not PASS. `finish-restore` verifies the
completion code and readable restored tables, records the outcome, and removes
only its identified temporary container and anonymous volume. Finish a running
operation before starting another. Inspect unavailable evidence rather than
blindly retrying create or destroying an unidentified container.

A lightweight health read checks manifest presence, shape, size and freshness.
It does not rehash gigabytes or run a restore. Archive integrity, prior full
restore proof and current runtime health are three different claims.

## Source, installation and activation

The database migration adds only three nullable provenance columns. Existing
collectors and backups remain readable. A rollback to the prior source does not
require dropping columns or rewriting history. Keep source recovery in Git.

After source validation, replace only the exact TimeAudit main collector and
AHK instance through the existing watchdog ownership/serialized launch pattern.
Do not kill all Python/AHK processes, restart Docker or reboot the PC. A normal
AHK replacement should allow its exit handler to flush. Keep startup grace and
verify fresh contract-2 database rows, unique sampling cadence, activity
persistence, ingester backlog and shared-health results. A code commit alone is
not activation; a synthetic test is not a fresh-agent or power-loss test.

Tests: project pytest regressions; native `test_timeaudit_state.ahk`; PCConfig
`Test-MemoryFreezeEvidence.ps1`, `Test-StutterEvidenceContract.ps1` and
`timeaudit_anomaly_increment.test.ps1`; .agents
`Test-TimeAuditDiagnosticsSkill.ps1`. Use an E-drive task temporary directory
and leave production dependencies unchanged when installing test-only packages.
## 实况自动运行结果

守护导出实况时，每个读数或发布阶段结束后在原 `telemetry_watchdog.log` 记录固定阶段名、耗时毫秒和成功标记。直读阶段名末尾的 `pg_statement`、`pg_lock` 分别表示数据库明确报告的语句、锁等待超时，`client_deadline` 表示客户端等待超时。其前一行记下超时时正在加载依赖、连接或等取数的时长（`client_import`、`client_connect`、`client_fetch`），等取数包含服务端执行和本机接收。中途超时可核对最后完成的一步。全程结束再追加一行：
live snapshot outcome: started=<守护本轮起时> ended=<导出结束时> status=<结果>。
时间带时区；updated 表示导出退出 0 且本次确实写入快照，
partial_timeout 表示超时前已写入本轮部分读数，timeout 表示超时且未写入，
failed 表示报错或未确认写入。若报错前曾写入部分结果，同轮日志另记 partially updated。
快照仍新、另一轮正在导出时照旧跳过。
守护健康状态及计划任务退出码各自沿用原口径。

现有项目快照各版的 `automatic_results` 输出 21–24：数据库提交、CSV 入库、Grafana 自检、待写样本补入。数据库发布流程另保留最近失败阶段和时刻（`log/*_failure_lane3.json`）；既有成功心跳仍用于判最近写成。CSV 复用原入库结果及待入份数，Grafana 复用守护 `watchdog_outcome.json` 的实际自检。整轮超时时，已完成的 Grafana 和数据库自检各留本轮实测时刻；没读到 Grafana 才保留上次的结果和时刻。Grafana 给服务结果，逐张看板没有出图回执。
