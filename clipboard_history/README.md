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

按 Ctrl+Alt+V 呼出或收起快捷剪贴板（无 Win 键，本地和 Moonlight 串流都能稳通）。Win+V 始终留给系统剪贴板历史，无需暂停热键脚本。TimeAudit.ahk 启动时预热一个隐藏的 QuickClipboard.exe，按键时把原窗口句柄发给它。进程退出后，下次按键会尝试重新拉起，失败时会提示。

输入即搜，支持精确子串和宽松分词末词前缀（精确命中组优先排在宽松分词命中之前，每组内仍按置顶和时间倒序）。搜“图片”或尺寸找图。最多列出 200 条匹配项，正文最多两行。图钉切换置顶，绿色图钉排在最上方，其余按时间倒序。右键、滚轮或 ↑↓ 选中，PgUp、PgDn 翻页。回车或左键点卡片会复制完整内容，确认原窗口已激活、修饰键已松开且剪贴板内容没变后发送一次 Ctrl+V，失败时提示。右侧双框图标仅复制。Esc 或点窗外关闭。中文选词期间，方向键、回车和 Esc 留给输入法。

- 发给手机走手机桥标准输入，文字广播成功后提示“已提交给手机”。发给笔记本会先恢复到本机剪贴板，再由现有三端同步转发，在线手机也可能收到。提示依据桥接计数，无法确认对端已粘贴。文件路径按文字发送。
- 「取手机新图」扫描手机常用截图目录与相机目录取最近一张图片并选中，可复制、置顶或发送；若最新一张是 HEIC/HEIF/AVIF 等暂不支持的格式会直接提示格式，不悄悄回退到旧图。图片发往手机下载目录或笔记本剪贴板，临时文件用完即清。锁定清空当前预览、缩略图和搜索结果。
- 跨端发送和取图时，写入请求、等待子进程退出和读完输出合计最多等 120 秒。超时会提示并恢复操作。发送超时后可先查看对端是否收到，避免重复发送。

部署时在项目根目录运行 `pwsh -NoProfile -File .\clipboard_history\Install-QuickClipboard.ps1`，用系统 .NET Framework 4 的 64 位编译器生成本机程序。安装脚本只编译，不启动、停止或重载进程。更新前须先退出旧版 QuickClipboard.exe。只更新浮窗时，由现有 TimeAudit.ahk 在下次呼出时以相同权限拉起新版，保留向管理员窗口粘贴的能力。热键入口变动后由维护者按部署安排重载 TimeAudit.ahk。旧的 quick_popover.py 仅留作回归对照。

浮窗预建主窗和搜索框，先画不透明的首页，再申请焦点。置顶由原生窗口样式和不激活的 SetWindowPos 完成。保留 ShowWithoutActivation 的同时须让 Form.TopMost 保持默认值，否则 .NET Framework 的 Show 仍会同步聚焦搜索框，激活卡住时首帧就画不出来。

后台用系统 winsqlite3 只读查库，库位置先看 `PERSONALOS_CLIPBOARD_DATA_ROOT`，否则取 PCConfig 机器登记。只在手动切换图钉时开写连接。按主库和 WAL 文件时间及数据库变更编号刷新最近记录，查询和解图均在后台。原生窗口直接按共享 v9 状态、开机时间和两种时钟判断解锁期。锁定、过期、状态缺失或无法识别时只显示解锁入口。只有点解锁才启动验证，只有点底栏跨端按钮才调用项目虚拟环境的 `clipboard_history.quick_transfer`，内容通过标准输入输出传递。

## 验证

```powershell
python -m unittest -v test_clipboard_history.py
python -m unittest -v clipboard_history.test_personal_access
python -m unittest -v clipboard_history.test_quick_popover
python -m compileall -q clipboard_history
pwsh -NoProfile -File .\clipboard_history\QuickClipboard.test.ps1 -Render "$env:TEMP\QuickClipboard-render"
```

原生测试在非交互窗口站的隐藏桌面运行，使用独立样本库、系统壁纸和隔离剪贴板，不读取真实剪贴板历史库。测试会暂停前台申请，检查首帧像素、搜索框和消息响应，模拟环形窗口顺序，验证搜索、缩略图解码、置顶、恢复、焦点与遮挡恢复、截图及 50 次开关。可用 `-Python` 指定项目虚拟环境。隐藏桌面无法验证实际桌面合成、HDR 与串流画面。实际输入法选词、系统热键与外部程序收键也须在交互桌面另验。

`test_personal_access` 使用已安装 B2 纯判定代码、合成状态文件与界面替身，不打开真实窗口或历史库；
覆盖已有期复用、四选一结果回读、取消、到期/锁定清屏与迟到结果丢弃。

真机测试必须先启动 collector 形成 baseline，再运行 `python -m clipboard_history.smoke_test --data-root <private-root>`。该测试主动写入唯一合成内容，验证普通 observation 与一次带 lineage 的历史恢复，不读取或输出测试前已有剪贴板。

跨 owner 消费只使用 `adapter_stdio.py` 的 `timeaudit.clipboard-export.request.v1` / `response.v1` 合同和 `(observed_at_utc,event_id)` checkpoint，不直接写 spool。source profile 固定为 `src.timeaudit.windows_clipboard`，明确不同于电脑活动来源 `src.timeaudit.pc_activity`。当 `include_payload=true` 时 stdout 是获准调用方的瞬时私密运输面，调用方必须直接管道消费，不得终端展示、写日志或缓存。
