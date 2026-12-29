# 电脑活动业务读取

`personal_activity_reader.py` 读取 TimeAudit 已保存的应用前台会话与 AHK 状态日志，用于本人理解库的工具使用习惯、生活节律与阶段变化。它不采集新数据、不修改数据库、不启动或修复采集器，不计算效率、专注或人格评分。

## 调用

在项目现有 Python 环境中运行，Docker 容器 `audit-postgres` 须已经可用：

```powershell
python personal_activity_reader.py --after 2026-09-01T00:00:00+08:00 --until 2026-10-01T00:00:00+08:00 --output <私有结果路径>
```

示例区间的结束必须已发生。两个时间都必须含时区；区间为左闭右开。可按任意明确区间查询，包含整月，按最多 24 小时分块；单块遇到 PostgreSQL 语句超时（`query_timeout`）或输出过大时二分重试至 1 小时，仍失败则返回错误，不截断为 168 小时或交付伪完整结果。本地排队、读取或预算耗尽超时报 `reader_timeout`（`query` 阶段，一次性 Docker 子进程超时保留 `docker_exec` 阶段），连接被拒或 Docker/目标容器不可达仍报 `docker_unavailable`；这类传输与环境错误均立即停止，不再缩小查询区间重试，这一规则同时适用于摘要入口。每个数据库语句只读、20 秒超时、5 秒锁等待，单块原始输出限制 32 MiB。不要将私有结果写入代码仓库。

内部传输 `query(sql, after, until, *, timeout=25)` 接受调用方本次剩余秒数，上限 25 秒，预算耗尽时直接失败。数据库语句时限最多为预算的 80% 和原来的 20 秒，连接后按剩余时间重新收紧。锁等待上限保持在 5 秒和初始语句预算以内。容器另为整个 psql 调用计时，到期向 psql 发中断信号，1 秒后仍未结束则强制退出。Windows 端的超时收尾不读子进程管道。

查询失败保留原原因码及 `diagnostic`。Docker 等待超时、执行失败和 psql 非零退出给出 `query_id`（PostgreSQL 的 `application_name`）、`statement_timeout_ms`；psql 非零退出还带 `sqlstate`、退出码、查询窗口及查询类别。语句超时返回的 SQLSTATE `57014` 可核实服务器取消。只有主机超时回执时，可按同一个 `query_id` 在 `pg_stat_activity.application_name` 查该查询的后台连接是否还存在。消息复用备份入口的凭据清理，不回传成功 stdout、原始行或 SQL 上下文。

实况磁盘排行在同一个 PostgreSQL 只读快照内先取小时汇总边界，再把边界作为时间常量交给原排行查询，以便使用已有时间索引并行读明细。取边界的时间计入排行的原语句预算。

Python 消费方调用 `read_activity(after_datetime, until_datetime, automation=[])`。入口在各查询及返回前调用现役 `C:\ProgramData\PCConfig\AuthorityHost\tools\personal_data_access.py` 的 `check_access('factor')`，只消费共享资料期；不弹验证、不另签期限，不提供跳过检查开关。`factor` 是旧业务分类名，不创建第二次验证。失败时由所属业务处理原精确原因。`query` 是内部数据库传输函数，业务消费方应使用 `read_activity`。

可选 `--automation-context <JSON路径>` 提供已知自动操作区间数组，每项包含 `after_utc`、`until_utc` 与 `source_ref`。仅用于标注交集秒数，原始测量不被扣减或改写；没有该标注不证明是人操作。读取上下文文件也先消费同一资料检查。不要凭应用名称自动判断是谁操作。

## 输出契约

`timeaudit.personal-activity.v1` JSON 返回请求区间、`observation`（查询时刻、耗时、块数、各表保存记录起始时间的最早/最晚值）、`semantics`、已知自动操作上下文及 `chunks`。

每个块包含自身区间、查询耗时、`coverage`、`anomalies`、`groups`。每组以 source/process_name/state 分开，返回观察时长的区间并集、原行时长之和、行数、开放行数、窗口模式、首尾观察时刻和至多两个代表原件主键。完整原件集合可用组条件和区间重新定位；代表主键不是完整原件清单。跨块行可重复计数，因此块行数相加表示读取行数，不能声称唯一会话总数。代码默认不选窗口标题、命令行、路径或正文；具体问题确需原上下文时由 TimeAudit 所属读取流程按主键另取。

- `foreground` 来自 `fact_process_context` 的 `is_foreground=1`。闭合会话使用起止时间裁切；`duration_ms` 与起止时间差超过 1 秒时记录异常。开放会话不外推，单列数量；窗口前已存在的开放行由 `unclosed_before_window_count` 提示，不能把旧未闭合行当作整个请求区间都在活动。
- 整段摘要 `read_activity_summary` 按原件主键去重。前一批读到前台会话未结束或起止相同，后续批次读到同一行补写的结束时刻，就用补全的起止时间算一次。始终没补全的行不计时。
- `ahk` 来自 `app_usage_logs` 的 start_time 与 duration_seconds。状态包括 physical_idle、display_off、lock、sleep、collection_gap、no_foreground_response、foreground_hung、capture_unknown；其他行为仅称 app_observed。
- 当前 AHK 从首次观测到键鼠（含串流）和 XInput 手柄都满 120 秒无操作且系统没有音频输出时开始算暂离。此前两分钟和音频豁免期间保留原状态，不倒扣，也不重算旧记录。手柄按键、按住控制或超过死区的摇杆／扳机算活动。逐条记录不保存输入来源、音频豁免标志或历史采集器版本，因此不能从 app_observed 倒推出有物理输入，也不能用当前判定方法反推历史。`Idle` 是无前台响应，`System_Idle` 对应用户暂离。
- 每组分别做区间并集；同源重叠通过 `overlapping_row_seconds` 提示。它表示重复累计的时长，不是独立重叠墙钟时长。AHK 的 cross_state_overlap_seconds 同理。两来源、不同应用之间都不可直接相加为本人时间。
- foreground 组额外输出与 AHK 各状态的交集。它保留“窗口还在前台，同时设备日志为空闲/熄屏”等事实，不自动把这一段认作本人使用。
- `recorded_union_seconds` 包括采集间隙标记这种已持久化记录；AHK 的 `explicit_collection_gap_seconds` 单列明确间隙，`non_gap_recorded_seconds` 仅表示非间隙记录并集。未覆盖秒数、缺口数量、最大缺口、首尾记录分别返回。保存边界不能证明连续覆盖；未知始终保留。

这是设备观察，不能直接断言本人在场、醒着或工作。手机明确交互等其他证据可由上游理解库共同解释，不由本 reader 改写。上游仅需保存必要聚合与 TimeAudit 原件定位，不建立第二套逐秒时序数据库。

## 验证

```powershell
python -m unittest test_personal_activity_reader -v
```

测试包含跨边界裁切、重叠并集、状态冲突、开放/异常会话、无前台与物理空闲的区别、已知自动操作交集、整月分块、超时分割和资料拒绝前零查询。真实读取验收应只回显区间、查询耗时、覆盖和计数，不在操作记录或聊天中输出应用轨迹。采集器、启动项、数据库结构与现有诊断 provider 不受此入口影响。

## 实况使用时间

`live_usage.py` 和 Grafana 屏幕使用时间面板 8 共用专注查询。持续使用电脑满 15 分钟计一段。切换程序时接续，缺测、无聚焦窗口或程序无响应造成的空当在两分钟以内接续。采集到暂离、锁屏、熄屏或睡眠就断开，暂离沿用采集器的键鼠、手柄和音频豁免判断。先按整段起止跨度判定是否满 15 分钟，再取这段与查询时段的交集。午夜不打断连续使用，按天或按小时查询可能看到不足 15 分钟的片段。程序排行只按查询时段内各自实际前台时间计算，最多列三个程序。只查到段内接续的空当时，保留这段时长，程序列表为空。网页读取这些片段、规则和覆盖截止时间。

关机历史按 Windows System 已保留的 Kernel-General 13/12 配对恢复，起点是系统登记的关机时刻，终点是下次开机；只覆盖活动未采到的区间。睡眠和唤醒事件成对时，缺测区间中相应部分记为睡眠。蓝屏转储头和重启事件能对上同一轮启动及停止代码时，从蓝屏到重启记为关机离线。只有开机或重启时点时，之前的空白仍是缺测。EventLog 6008 是事后补写，自带的时间不能当作精确断电起点。没有相应证据的其余空白仍是缺测。读取时按系统事件计算，无须修改历史表。
