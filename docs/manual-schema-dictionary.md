# 📖 TimeAudit 数据库全字段词典（6 张表 · 每一列含单位）

> 本子册承接 [使用手册.md](../使用手册.md#5-数据库记了什么6-张表--字段编码) 第 5 章的完整 6 张表字段词典。
> 返回主册：[使用手册.md](../使用手册.md#5-数据库记了什么6-张表--字段编码) ｜ 原始建表定义：[schema.sql](../schema.sql) ｜ 架构与表口径：[ARCHITECTURE.md](../ARCHITECTURE.md#表与关键含义) ｜ 78 面板精讲：[manual-dashboards.md](manual-dashboards.md)。

## 目录
- [1. 整机体检表（`fact_system_hardware`）](#1-整机体检表)
- [2. 进程资源账单（`fact_process_activity`）](#2-进程资源账单)
- [3. 前台窗口日记（`fact_process_context`）](#3-前台窗口日记)
- [4. 进程生死簿（`fact_process_lifecycle_events`）](#4-进程生死簿)
- [5. 程序档案库（`dim_process_registry`）](#5-程序档案库)
- [6. 使用时长流水（`app_usage_logs`）](#6-使用时长流水)

> 普通人查阅用：每张表的**每一个字段**都用大白话解释，并标注**单位/取值范围**。不用记，需要时来查。

## 1. 整机体检表

**① `fact_system_hardware` — 整机体检表（每 ~1 秒一行）**

| 字段 | 大白话含义 | 单位 / 取值 |
|---|---|---|
| `timestamp` | 这一拍的采样时刻 | 时间（北京时间）|
| `measurement_quality.game_displayed_fps` | 浮窗最近一秒的帧率，缺测留空。查历史应取 public.frame_rate，优先用 RTSS 批次 | 帧/秒（FPS）|
| `current_fps` | 采集原值，用于核对末帧耗时 | 1/秒 |
| `average_fps` | 原始窗口均值 | 帧/秒 |
| `one_percent_low_fps` | 最差 1% 时刻的帧率（反映偶发卡顿）| 帧/秒 |
| `frametime_ms` | 画一帧花的时间 | 毫秒（ms）|
| `frametime_jitter` | 相邻两帧耗时差（抖动，越大越不顺）| 毫秒 |
| `cpu_total_usage` | CPU 总占用率 | %（0–100）|
| `cpu_vcore_voltage` | CPU 核心供电电压 | 伏特（V）|
| `cpu_clock_mhz` | CPU 运行频率 | 兆赫（MHz）|
| `cpu_package_temp` | CPU 封装温度 | 摄氏度（℃）|
| `cpu_package_power` | CPU 封装功耗 | 瓦特（W）|
| `system_dpc_latency` | 用户态 sleep 额外等待的抖动，不是内核 DPC/ISR 延迟 | 微秒（µs）|
| `system_context_switches` | 每秒线程上下文切换次数 | 次/秒 |
| `gpu_usage` | GPU 利用率 | %（0–100）|
| `gpu_core_voltage` | GPU 核心电压 | 伏特（V）|
| `gpu_core_clock` | GPU 核心频率 | 兆赫（MHz）|
| `gpu_mem_clock` | GPU 显存频率 | 兆赫（MHz）|
| `gpu_core_temp` | GPU 核心温度 | 摄氏度（℃）|
| `gpu_hotspot_temp` | GPU 最热点温度 | 摄氏度（℃）|
| `gpu_board_power` | GPU 整卡功耗 | 瓦特（W）|
| `gpu_throttling_reasons` | NVIDIA 驱动报告的 GPU 降频原因；`0x400` 为可靠性限频，`0x200` 为板卡限制，`0` 为没限频，空值为缺测 | 位掩码 |
| `pcie_bus_utilization` | PCIe 数据通道利用率，收发任一项读失败就留空 | %（0–100）|
| `system_ram_usage_pct` | 物理内存占用率 | %（0–100）|
| `system_commit_size_gb` | 系统提交（承诺给程序的）内存量 | GB |
| `system_hard_page_faults` | 每秒需要从存储读取页面的硬缺页次数，不能单独判定内存不足 | 次/秒 |
| `disk_max_latency_ms` | 磁盘最大响应延迟 | 毫秒（ms）|
| `disk_read_mb_s` | 整机物理磁盘实际读取速率（基于 Windows `IOCTL_DISK_PERFORMANCE`，不含内存页缓存命中与管道 IPC）| MB/秒（MiB/s）|
| `disk_write_mb_s` | 整机物理磁盘实际写入速率（基于 Windows `IOCTL_DISK_PERFORMANCE`，不含内存页缓存命中与管道 IPC）| MB/秒（MiB/s）|
| `network_ping_ms` | 网络往返延迟（Ping）| 毫秒（ms）|
| `is_packet_loss` | 是否丢包 | `1`=丢包 / `0`=正常 |
| `network_jitter` | 网络抖动（延迟波动）| 毫秒（ms）|
| `cpu_ccd0_usage` | CCD0（3D 大缓存核，游戏主力）负载 | %（0–100）|
| `cpu_ccd1_usage` | CCD1（高频核，多线程主力）负载 | %（0–100）|

## 2. 进程资源账单

**② `fact_process_activity` — 每个程序的资源账单（每 ~3 秒、每个活跃进程一行）**

| 字段 | 大白话含义 | 单位 / 取值 |
|---|---|---|
| `timestamp` | 采样时刻 | 时间 |
| `process_key` | 进程档案 ID（指向档案库 `dim_process_registry`）| 整数 |
| `os_pid` | 操作系统进程号（任务管理器里的 PID）| 整数 |
| `proc_cpu_usage` | 该进程 CPU 占用（**整机口径**，已按 32 核归一化）| %（0–100，多线程也不超 100）|
| `proc_gpu_usage` | 该进程 GPU 占用 | %（0–100）|
| `proc_ram_mb` | 该进程物理内存占用 | 兆字节（MB）|
| `proc_vram_used_gb` | 该进程专用显存占用（仅 NVIDIA 独显）| 吉字节（GB）|
| `proc_vram_shared_mb` | 该进程共享显存（占用的系统内存当显存）| 兆字节（MB）|
| `proc_disk_read_rate_mb` | 磁盘读取速率 | MB/秒 |
| `proc_disk_write_rate_mb` | 磁盘写入速率 | MB/秒 |
| `proc_disk_iops` | 每秒磁盘读写操作次数 | 次/秒（IOPS）|
| `proc_network_send_kb` | 网络发送速率（按连接占比估算）| KB/秒 |
| `proc_network_recv_kb` | 网络接收速率（按连接占比估算）| KB/秒 |
| `proc_active_connections` | 活跃 TCP 连接数 | 个 |
| `proc_remote_ip_port` | 远端连接地址 | `IP:端口`（逗号分隔多个）|
| `proc_cpu_affinity` | CPU 亲和性（被允许运行在哪些核上）| 位掩码（`-1`=全核 / `-2`=未采集）|
| `proc_thread_count` | 线程数 | 个 |
| `is_not_responding` | 窗口是否卡死（任务管理器同源 `IsHungAppWindow` 判定）| `1`=卡死 / `0`=正常 |

## 3. 前台窗口日记

**③ `fact_process_context` — 前台窗口日记（每次切窗口一行）**

| 字段 | 大白话含义 | 单位 / 取值 |
|---|---|---|
| `timestamp` | 该前台会话开始时刻 | 时间 |
| `process_key` / `os_pid` | 进程档案 ID / 系统 PID | 整数 |
| `is_foreground` | 是否前台（该表只记前台切片，故恒为 `1`）| `1`=前台 |
| `window_title` | 窗口标题（如网页名、文档名、微信聊天对象或群名）| 文本 |
| `window_mode` | 窗口形态 | `2`=全屏/无边框 / `3`=普通窗口 |
| `end_timestamp` | 该会话结束（切走）时刻 | 时间 |
| `duration_ms` | 这次连续聚焦了多久（跨睡眠会被截断，不把睡觉算成「在用」）| 毫秒（ms）|

## 4. 进程生死簿

**④ `fact_process_lifecycle_events` — 进程生死簿（每次开/关程序一行）**

| 字段 | 大白话含义 | 单位 / 取值 |
|---|---|---|
| `event_timestamp` | 事件发生时刻 | 时间 |
| `process_key` / `os_pid` | 进程档案 ID / 系统 PID | 整数 |
| `event_type` | 事件类型 | `START`=出生 / `EXIT`=死亡 |
| `process_lifetime` | 进程存活了多久（仅 EXIT 有值）| 秒 |
| `exit_code` | 退出码（如 `0xC0000005`=内存越界）| 十六进制字符串 |

## 5. 程序档案库

**⑤ `dim_process_registry` — 程序档案库（首次见到该程序时建档）**

| 字段 | 大白话含义 | 单位 / 取值 |
|---|---|---|
| `process_key` | 进程档案唯一 ID | 整数 |
| `process_name` | 进程名（如 `chrome.exe`）| 文本 |
| `executable_path` | 程序文件的完整路径 | 文本 |
| `parent_process` | 父进程名（谁启动了它）| 文本 |
| `command_line` | 完整启动命令行（浏览器/微信等敏感参数已脱敏）| 文本 |
| `is_elevated` | 是否以管理员权限运行 | `1`=管理员 / `0`=普通 / `-1/-2`=查不到 |
| `service_name` | 若是 svchost，还原出它背后的服务名 | 文本 |
| `signature_status` | 数字签名校验结果 | `1`=有效签名 / `0`=无签名 / `-1/-2`=校验出错 |
| `created_at` | 首次发现该程序档案的时刻 | 时间 |

## 6. 使用时长流水

**⑥ `app_usage_logs` — 使用时长流水（AHK 记录器写入）**

| 字段 | 大白话含义 | 单位 / 取值 |
|---|---|---|
| `id` | 行号 | 整数 |
| `start_time` | 这段使用的起始时刻 | 时间 |
| `duration_seconds` | 持续了多少秒 | 秒 |
| `process_name` | 用的哪个程序（特殊值：`System_Idle`=暂离、`System_DisplayOff`=息屏、`System_Sleep`=睡眠、`LockApp.exe`=锁屏）| 文本 |
| `window_title` | 窗口标题 | 文本 |

