# 进程明细与长期统计

用户在 DU3 选择：逐进程明细保留最近 60 天，另存长期小时、日汇总。
仅 `fact_process_activity` 改用这项策略。前台会话、AHK 使用时长、硬件采样、生命周期事件继续原有保留范围。

## 看板与统计含义

- 原资源排行、磁盘/网络累计量和整机趋势面板直接读混合查询，不另建一套看板。资源看板增加 CPU、内存的应用合计小时/日趋势，保留原友好应用名称。曲线在缺测处插入 NULL 断线点，不把采样空洞画成连续线；日段按日、小时段按小时、近期细粒度按实际查询桶处理。
- `activity_process_stats(p_from, p_to, p_step)` 是 `activity_app_stats` 的只读同参同列版本，给只用单进程口径的排行（实况“谁在占”的排行、磁盘、网络、线程四张榜）用：行、分组、时间窗口和其余统计列完全相同，只是 `app_total_*` 一律为 NULL（计数为 0），省掉原始尾段按“时刻、程序、路径”排序算应用合计的那一步。24 小时窗口实测从 12–21 秒降到 4–7 秒左右。需要应用合计的趋势图继续用 `activity_app_stats`。由 `process_activity_retention.py install` 装入，不需要重启采集。
- 最近 60 天可查逐进程明细。只清理上界早于截止时刻的完整周分区，因此周边界最多多留不足一周。
- `activity_app_hour/day` 按应用名和可执行路径分组，保留各项指标的总和、有效样本数、峰值、采样数和无响应采样数。同时保存原单进程样本口径和 `app_total_*` 应用合计口径：应用合计先按同一时刻、应用名和路径将多个 PID 相加，每个采样时刻仅贡献一次；各指标独立计有效样本数。汇总不保存 PID、进程注册键、命令行或远端地址。原注册维表和其他事实表的保留策略不变。
- 日界为北京时间。日均值使用各指标总和除以各指标有效样本数，不能平均小时均值。NULL 不补零；零确实采到了才是零。未注册的应用保留为显式未知应用，不因维表缺失消失。
- 资源排行第 1 板的平均专用显存直接使用总量和非空记录数，不提前舍入；查询同行给实况接口提供专用显存非空记录数，Grafana 表格沿用既有列。旧采集的补零也可能计入这一列，历史记录的数值和计数仍不足以确认真实零占用。
- 原进程排行保留**单进程采样**口径并在标题标明；新的应用趋势使用**应用合计**口径。同一应用 A 两个 PID 同时 40% 和 30%，A 的应用合计峰值是 70%，单进程峰值是 40%；若另一应用 B 同刻 20%，整机峰值是 90%。错时出现的 40% 和 30% 不能相加成 70%。两套统计均长期保存，旧明细退役后仍可查询 A 的合计峰值。
- 磁盘和网络“活跃样本”排行保留原筛选条件，另存其有效计数与统计；整机累计量仍包括所有样本，微小速率不会被筛选丢掉。
- 累计读写/网络量沿现有 `速率 × 3.1 秒` 口径，为**估算**。网络本身是整机速率按连接数量占比分摊，并非逐进程精确计量。不会把休眠、停机或缺测跨度乘进总量。
- 完整且已汇总的小时/日走持久汇总；近期查询两端不足一小时和尚未汇总的尾段仍读原始数据。近期小于一小时或非整小时倍数的时间桶保持原采样分辨率。已退役的历史边界不足一小时只能按完整小时统计，不能伪造秒级精度；零宽或倒置的时间范围返回空集合。
- PID、IP、亲和性、窗口关联、分钟级卡死/泄漏等细节只读尚存明细。面板标题/说明明确最近 60 天；跨越已退役历史时，空白不表示零活动或无异常，卡死面板不会把已丢失的历史显示成“无卡死”。

## 工作方式

实现位于 `process_activity_retention.py`，由 `main.py` 已有的 12 小时维护任务串行调用，不新增计划任务或后台进程。维护 SQL 单条超时明确为 900 秒，旧分区锁等待仍限 5 秒；采集连接池的 5 秒默认超时不变。取消或查询超时使当前事务回滚，已提交日段可以继续。

应用回填/周期刷新及应用 reader 的原始首尾窗口，只对该时间窗涉及的不同进程键查询身份主键，复用本条 SQL 内的小身份集，避免扫描整个身份维表。活动样本本身不物化，不增加永久缓存；系统 reader 保持原路径。CPU/内存趋势中间结果只选择时间、应用身份和该指标的 sum/count/max，让无关统计列可被裁剪；图例先显示均值或峰值，再显示应用名和完整路径。

一行 `activity_retention_state` 保存部署开关、原始明细起点、首次回填已完成日段的上界和完整汇总覆盖上界。首次安装 `enabled=false`：安装、回填和看板部署均不会自行启用清理。完整回填结束后才标记汇总可读；每个日段的汇总与 `backfill_until` 同事务提交；首次回填中断后重跑从已完成上界继续，失败段会重新执行。未完成的首次回填仍由原始数据提供查询。完整回填后再明确运行 `backfill` 则从尚存原始数据起点全量重算，供补写旧行后刷新。

周期维护重算最近两天，并补齐上次维护结束之后的所有时间，跨长停机/维护失败不会跳过中段。应用汇总在同一事务内按整小时分段查询，每段只取该小时的记录，排序用的 `work_mem` 在当前事务内设为 64 MB，避免整天的排序占用大量临时磁盘。整机汇总沿用整段查询。小时覆盖窗口采用替换写入，日汇总由持久小时重新合并；相邻分区在同一天分界、前一半日已经退役时，也不会擦掉前半日汇总。超过两天才补写的旧活动数据，可运行 `backfill` 更新；最终退役前始终再扫描源分区。

启用后，最终退役操作在同一事务内对旧分区持 `SHARE` 锁，按日重建它的汇总并核对应用小时采样数与原始行数。该锁阻止旧分区迟到写入，允许普通 SELECT 和当前分区实时写入继续。只有最后 DROP 前，才按顺序请求 `ONLY` 父表和目标旧分区的 `ACCESS EXCLUSIVE NOWAIT`；任一处忙即回滚当前分区，不等待成环，不继续越过它删除后续分区。已经提交的较早分区保留成果；当前失败分区的原始明细和本事务开始前的汇总保持，明细起点不会跨过它。

取得初始旧分区锁最多等待 5 秒；回填、核对或 DROP 失败也回滚当前分区。最终短锁忙会沿原异常路径让 `main.py` 的本轮维护返回失败，使用已有 30–300 秒有界退避重试；CLI 本次失败退出，之后重跑同一 `maintain` 即可，不必踢掉读者或重置进度。既有数据库建议锁仍负责多个维护/CLI 的串行。分区必须有显式时区、整小时边界且在 `public`；不支持的结构保留并报错。

锁顺序依据 PostgreSQL 15 官方文档：[删除分区还需要父表排它锁](https://www.postgresql.org/docs/15/ddl-partitioning.html#DDL-PARTITIONING-DECLARATIVE-MAINTENANCE)、[`SHARE`、`NOWAIT` 与 `ONLY` 的含义](https://www.postgresql.org/docs/15/sql-lock.html)。不能在持旧 child 锁时等待父表排它锁，因为普通 reader 或迟到 writer 可以先持父锁再请求 child；父表排它锁也不能覆盖整个汇总阶段。

## 部署顺序（回填、导入看板、验收后启用）

数据库命令使用已有合法凭据注入的 `TIMEAUDIT_DB_PASSWORD` 环境，不把凭据写进脚本或输出。先合并源码并同步活动检出，再执行：

```powershell
$ta = 'E:\Projects\Tools\TimeAudit'
$python = "$ta\.venv\Scripts\python.exe"
& $python "$ta\process_activity_retention.py" install
& $python "$ta\process_activity_retention.py" backfill --max-days 1
# 观察首日实际 source_rows、elapsed_seconds、source_rows_per_second，再接续：
& $python "$ta\process_activity_retention.py" backfill
& $python "$ta\process_activity_retention.py" status
# 此时必须保持 enabled=false；完整回填后 summaries_ready=true。
```

本次仅部署以下四份 JSON，保留原 UID、原文件夹和数据源 `P7A9DAD60F8AB4C18`；不恢复仓库中另外两份未改动看板：

```powershell
$dashboards = @(
  'addforex__🔍 进程取证与安全审计舱.json'
  'addmc8x__🚀 前台交互与流畅度诊断舱.json'
  'addrd7x__🐀 资源大户与后台内鬼.json'
  'b7d809e5-d072-4d24-ae23-c573bfcabc56__🖥️ 整机硬件能效与系统资源大盘.json'
)
foreach ($dashboard in $dashboards) {
  & $python "$ta\restore_grafana.py" --file (Join-Path "$ta\grafana_dashboards" $dashboard) --dry-run
  if ($LASTEXITCODE -ne 0) { throw "Dashboard validation failed: $dashboard" }
}
```

看板导入可使用 Chrome 中已有的登录会话，或已有合法凭据环境下的 Grafana API。使用可用的现有方式继续即可，不要求必须由用户手动完成 GUI，也不因缺少无人值守 API 凭据就把已登录的浏览器会话当成不可用。本机 Grafana 入口为 `http://127.0.0.1:43000`；外部入口以现役转发配置为准。

按原 UID 覆盖这四份看板，保留原文件夹和既有数据源。API 导入前回读原 `meta.folderUid` 并按原值请求；当前 `restore_grafana.py` 写接口固定使用空 `folderUid`，只有原看板确在根目录时才能直接用于该目标，其他文件夹使用保留其原值的请求。上面的逐文件 dry-run 不会写入 Grafana。

导入后通过 Grafana API 或现有 SQLite **只读**入口回读四份定义、UID、文件夹和数据源，核对查询及提示；其他两份未改看板保持不变。仓库快照沿 `backup_grafana._dashboard_documents_from_sqlite` 和 `normalize_dashboard_for_public_backup` 同步正常版本号及默认字段，不复制机器本地数字 ID 或凭据，不直接改 SQLite 代替正常导入。

选一个旧完整日和一个近期跨小时窗口，用直接 SQL 与 `activity_app_stats` 核对各指标 sum/count/max、采样数及应用合计峰值，并在看板中核验近期曲线和历史统计可见。独立审查、四份定义读回及这些真实验收完成后，再执行下面的清理步骤；仅完成源码、回填或导入不表示旧分区已经退役：

```powershell
& $python "$ta\process_activity_retention.py" enable
& $python "$ta\process_activity_retention.py" maintain
& $python "$ta\process_activity_retention.py" status
```

`backfill --max-days 1` 只完成一个最多 24 小时的段，不声明全量覆盖、不启用删除。随后普通 `backfill` 从进度继续。CLI 每段输出源样本数、耗时和样本/秒；首段样本密度可能不同于后续，按实际后续段持续修正估时，不能拿分区物理字节除首段样本吞吐冒充准确磁盘吞吐。回填仅持普通读锁及汇总写锁，可继续采集；父任务同时监测落库新鲜度与查询延迟。

`maintain` 会实际删除已完成最终汇总的旧分区；首次真实回填/退役可能耗时。最终通过数据库读回剩余分区上界、汇总表大小、`raw_since`，检查最近 60 天仍完整存在，并核对采集心跳/落库新鲜度。已运行的旧 `main.py` 需要沿现有无窗口启动/看门狗路线重启一次，才能接入新的周期维护；停止/恢复窗口如实记录。无需打开浏览器或操作 GUI。

单独换版优先使用现役 `TimeAudit_Watchdog`（`wscript.exe telemetry_watchdog_hidden.vbs`）。先确认 DB、LHM、ingester 健康且无备份冲突；在同一 `Global\TimeAuditTelemetryWatchdogMutex` 内定向停止精确旧 `main.py` 进程，释放后触发该既有看门狗任务，让它按缺失进程恢复支路创建隐藏 `pythonw.exe`，回读新 PID、心跳和活动落库。不要用 `TimeAudit_AutoStart` 代替纯引擎重启：其批处理会启动 Docker Desktop 程序，可能激活 GUI。源码支持的路线不等于这次已经做过生产重启。

在原 Grafana 看板中检查三件事：最近一小时曲线；三个月资源排行及 CPU/内存趋势；超过 60 天的细节面板保留提示。沿当前可用的浏览器会话完成可见体验验收，SQL 测试不能代替这一步。

## 回退与恢复边界

```powershell
& $python "$ta\process_activity_retention.py" disable
```

该命令与维护共用串行锁；在跑的分区事务完成后才会取得锁并关闭后续清理。需要立即中止在跑维护时，先按现有运行管理方式结束该维护连接/进程，让当前数据库事务回滚，再执行 disable；不要并发强改状态。

**尚未退役任何分区时**：关闭开关即可保留全部明细；可恢复旧版看板和代码，新增汇总表留待确认不再使用后处理。

**已经退役旧分区时**：关闭开关只停止以后的退役，小时/日汇总不能还原 PID、命令行、IP 或每秒样本。保留混合查询看板和 reader；直接还原旧 SQL 会让历史统计空白。若确需恢复明细，先在隔离数据库还原既有完整备份、核对目标分区，再安排定向恢复和状态起点调整，不覆盖正在采集的数据库。未核验备份可用之前，不能承诺明细可回滚。

## 回归

`test_process_activity_retention.py` 使用真正的 PostgreSQL，仅接受名称以 `timeaudit_retention_test` 开头的独立合成数据库。数据全为人工构造，测试不连接生产数据库。

```powershell
$env:TIMEAUDIT_RETENTION_TEST_DSN = 'postgresql://postgres@127.0.0.1:<测试端口>/timeaudit_retention_test'
& $python -m unittest test_process_activity_retention test_process_activity_retention_concurrency test_main_cadence test_grafana_dashboard_contract test_restore_grafana -q
```

覆盖 NULL/加权、多 PID 应用合计与错时峰值、每条曲线的小时/日缺测断线、真实 main 入口的短超时池接线和取消回滚、首次回填断点接续、日界与非日界分区、重复回填、晚到样本、60 天跨界、长维护中断、混合查询边界、细粒度分辨率、整小时原始表零行索引探测、DROP 失败回滚、并行维护互斥和所有改后 SQL。三连接并发反例覆盖普通父表查询、迟到 writer 先持父锁等待 child、直接 child reader、汇总期间当前分区 INSERT、失败回滚后的完整重试和保留起点连续性。合成回归通过不等于生产回填、看板发布或空间回收已经完成。
