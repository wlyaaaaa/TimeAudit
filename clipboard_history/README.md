# TimeAudit 电脑剪贴板历史 sidecar

这是 TimeAudit 独立的 Windows 用户态采集器。当前交互会话中新复制的文本、链接、文件路径和图片只写入带 WAL/FTS5 的私密 SQLite，不依赖 main.py、Docker、PostgreSQL 或 Grafana。

## 不变量

- 采集器使用 `AddClipboardFormatListener` / `WM_CLIPBOARDUPDATE`，不轮询剪贴板，不安装键盘 hook、DLL、驱动或 Session 0 服务。
- 首次启动、解锁、恢复和从暂停继续时只建立 sequence baseline，不导入此前的当前内容。
- 文本、链接和路径每次复制都是独立事件，内容 SHA-256 只复用 blob。图片按尺寸和完整像素去重，正常重复制更新排序，恢复同图不刷屏。
- `ExcludeClipboardContentFromMonitorProcessing` 和 `CanIncludeInClipboardHistory=0` 会阻止本地保存；`CanUploadToCloudClipboard=0` 不会。
- 疑似密钥不自动采集。识别常见凭据格式、私钥块、带明确字段的凭据和像密码的独立字符串。普通备注里的随机字符不会单凭字符复杂度被拦，备注里出现明确凭据时整条跳过。只记录跳过原因，原文不入库。
- 采集 PNG、CF_DIB 和 CF_DIBV5。图片使用 Pillow 解码，最多 2400 万像素，按无损 PNG 单张最多 12 MiB。图和缩略图合计最多 120 MiB、最多 50 张，优先淘汰最旧未置顶图片。空间全被置顶图占用时跳过新图。不可用或超限项仅记原因。
- 新采集器启动时在 v1 库中增建 clipboard_images、clipboard_pins 两张表，旧记录不改。备份随库保留，旧查看器和增量协议不导出图片。查询保持只读，手动置顶才用独立写连接。
- 查看器使用 SQLite `mode=ro` 与 `query_only=ON`；FTS5 缺失时明确失败，不回退为长期全表扫描。
- “再次复制”写入注册格式 `PersonalOS.ClipboardHistory.RestoreV1`；采集器仅在 marker 与原事件内容一致时标记 `history_restore` 和 `restored_from_event_id`。
- 私密数据库、WAL、hash、FTS、控制状态和 heartbeat 不得进入本 PUBLIC 仓库、日志、异常文本、浏览器缓存或命令行。

## 入口与运行

机器级精确路径、ACL、计划任务、开始菜单快捷方式、watchdog、G 盘热备和恢复命令由 PCConfig 登记。项目内入口为：

- `collector.pyw`：隐藏 Win32 消息窗口采集器；
- `viewer.pyw`：原有 Tkinter 桌面查看器，仍可单独使用；
- `adapter_stdio.py`：显式调用的版本化 JSON/stdio 只读增量出口；
- `backup.py`：SQLite Online Backup、一致性验证和空目录恢复；
- `smoke_test.py`：只输出 marker SHA-256/计数的真机回环测试。

查看器的时间列和日期筛选统一使用固定中国标准时间（UTC+8），数据库与跨 owner
适配器仍保留规范 UTC 时间戳。

查看器与 PCConfig 的个人资料访问共用同一个解锁期和截止时间。已有有效解锁期时直接显示；
否则先保持历史列表、详情和搜索内容为空，由“解锁个人资料”按钮打开现役四选一验证。
取消只结束本次验证，不重试或续期。资料到期、主动锁定、正在关闭或状态不可用时立即停止取用并清屏，
慢查询的迟到结果不会重新显示；后台采集及原始记录保持原样。

该入口依赖已安装的 PCConfig Broker 和 B2 判定模块。首次状态确认与验证在窗口内异步执行，
后续仅通过既有 UI 定时器只读共享状态，不反复启动 Broker、不建立另一个授权库。

完整历史已接入密码中心主窗口「剪贴板历史」。PCConfig 已退役原开始菜单别名。活动库属于 E 盘持久数据层，G 盘只做近线恢复副本，查询不依赖 G。

## 快捷剪贴板

快捷剪贴板基于 `clipboard_history/ecopaste/` 内的开源 `ayangweb/EcoPaste`（`v2.4.1`，Apache-2.0，纯 Go + NSGo Direct2D）精简分叉编译而成，直接产出 `QuickClipboard.exe`。

- **热键与进程托管**：`QuickClipboard.exe` 原生注册 `Ctrl+Alt+V`（`MOD_NOREPEAT`）呼出或收起面板（无 Win 键，本地和 Moonlight 串流都能稳通，松键后面板保持常开），默认关闭 `Win+V` 接管（`winV: false`），系统原生 `Win+V` 始终不受影响。`TimeAudit.ahk` 启动时以相同权限拉起 `QuickClipboard.exe`（保留向管理员窗口粘贴的能力），并通过轻量 30 秒后台定时检测在意外退出时自动补拉。
- **外观与语言默认**：默认固定浅色主题（`appearance.theme = "light"`，对应 `settings.ThemeLight`）、简体中文（`zh-CN`）与 `#00A650` 正绿强调色；系统切换深色模式不会自动把面板翻成深色，设置页仍保留「浅色 / 深色 / 跟随系统」三项可选。
- **采集与密文防线**：读取任何剪贴板内容前先检查 Win32 排除格式（`ExcludeClipboardContentFromMonitorProcessing`、`Clipboard Viewer Ignore`、`CanIncludeInClipboardHistory=0`；不拦截 `CanUploadToCloudClipboard=0`），并复用 TimeAudit 疑似密钥规则（BitLocker 恢复密钥、显式凭据字段、PEM 私钥、高熵密码），默认直接跳过不入库。
- **数据目录与首启导入**：默认按 `ECOPASTE_HOME` → `PERSONALOS_CLIPBOARD_DATA_ROOT\ecopaste` → PCConfig 机器登记的 `clipboard_history_data_root\ecopaste` → `%LOCALAPPDATA%\PersonalOS\ClipboardHistory\ecopaste` 解析，发布构建落在 `prod\` 子目录（如 `E:\Data\TimeAudit\ClipboardHistory\ecopaste\prod\`）。首次检测到有效个人资料解锁期时，以只读方式（`mode=ro`）一次性从同级 `clipboard_history.sqlite3` 导入最近最多 60 条记录（置顶文本/图片优先，写入 `.timeaudit-seed-v1.done` 标记后不再重复）。
- **个人资料锁闸门**：原生直接校验共享 v9 状态、系统开机时间、墙上时钟与 `QueryPerformanceCounter` 单调时钟。锁定、过期、状态缺失或异常时立即清屏并禁用搜索、设置、备份、清理、筛选、建组和跨端传输等敏感入口，只保留“解锁个人资料”按钮触发四选一验证。
- **交互、中文输入法与跨端传输**：默认单击或回车直接复制并等待物理修饰键松开后粘贴回原窗口（若 Alt/Win 超时仍按下则安全取消粘贴）。搜索框、分组名与备注输入框在中文输入法组词期间自动让出 `Esc`、`Enter`、`Backspace`、`Delete`、`↑`/`↓` 和 `PageUp`/`PageDown`，取消或选词不会误关面板、误删条目或提前粘贴。底栏与右键菜单提供「发给笔记本」「发给手机」「取手机新图」三项动作，点击时按标准输入输出 JSON 调用项目虚拟环境的 `clipboard_history.quick_transfer`（上限 120 秒，内容不进命令行参数），前后均复核解锁期。
- **部署与编译**：在项目根目录运行 `pwsh -NoProfile -File .\clipboard_history\Install-QuickClipboard.ps1`（使用 `CGO_ENABLED=0` 与发布 `ldflags` 编译输出至 `E:\Tools\TimeAuditQuickClipboard\QuickClipboard.exe`，并禁用上游自动更新检查以防被覆盖）。安装脚本只编译，不启动、停止或重载进程；更新前须先退出旧版 `QuickClipboard.exe`。

## 验证

```powershell
python -m unittest -v test_clipboard_history.py
python -m unittest -v clipboard_history.test_personal_access
python -m unittest -v clipboard_history.test_quick_popover
python -m compileall -q clipboard_history
pwsh -NoProfile -File .\clipboard_history\QuickClipboard.test.ps1
```

`QuickClipboard.test.ps1` 会在 `clipboard_history\ecopaste` 内执行全部 22 个 Windows 包的 `go vet`、`go test -count=1`（覆盖密码中心排除格式、密钥过滤、默认设置、v9 锁闸门与设置/备份防绕过、只读首启导入、修饰键松开防错按、跨端 JSON 协议与面板 UI 交互），并在隔离临时目录中验证 `Install-QuickClipboard.ps1` 的发布构建，不触碰现役 `E:\Tools\TimeAuditQuickClipboard`。实际桌面合成、输入法选词与外部程序粘贴仍须在交互桌面另验。

`test_personal_access` 使用已安装 B2 纯判定代码、合成状态文件与界面替身，不打开真实窗口或历史库；
覆盖已有期复用、四选一结果回读、取消、到期/锁定清屏与迟到结果丢弃。

真机测试必须先启动 collector 形成 baseline，再运行 `python -m clipboard_history.smoke_test --data-root <private-root>`。该测试主动写入唯一合成内容，验证普通 observation 与一次带 lineage 的历史恢复，不读取或输出测试前已有剪贴板。

跨 owner 消费只使用 `adapter_stdio.py` 的 `timeaudit.clipboard-export.request.v1` / `response.v1` 合同和 `(observed_at_utc,event_id)` checkpoint，不直接写 spool。source profile 固定为 `src.timeaudit.windows_clipboard`，明确不同于电脑活动来源 `src.timeaudit.pc_activity`。当 `include_payload=true` 时 stdout 是获准调用方的瞬时私密运输面，调用方必须直接管道消费，不得终端展示、写日志或缓存。
