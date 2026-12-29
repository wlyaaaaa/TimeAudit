# TimeAudit

- **这是什么：** 记录这台 Windows 电脑的硬件、进程、窗口使用、活动状态和游戏帧率，供事后回看卡顿与使用时间。剪贴板历史单独存放，从密码中心的「剪贴板历史」查看。
- **按 Ctrl+Alt+V** 呼出或收起[快捷剪贴板](clipboard_history/README.md#快捷剪贴板)（无 Win 键，串流与本机都稳通）。**Win+V** 仍打开 Windows 自带的剪贴板历史。快捷剪贴板随热键脚本预热，打开即可输入。搜文字、链接、路径和图片，点图钉置顶，回车或点卡片直接粘贴到原窗口。右侧双框仅复制。右键或 ↑↓ 选中后可发手机、笔记本，也可取手机新图。Esc 关闭。
- **看本机仪表盘**　数据库常驻，Grafana 按需启动。首次使用或看板已暂停时，让 AI 先确认 PostgreSQL 可用，再在项目目录运行 `.\tools\Start-GrafanaOnDemand.ps1 -Action Start -SkipTunnel`。打开 `http://localhost:43000` 看图，各面板怎么读见 [使用手册](使用手册.md)。
- **游戏左上角监控**默认显示。所有游戏共用透明浮窗，普通画面和 HDR 画面使用相同配色。顶部是游戏 FPS、图形接口和北京时间。最近约一秒，游戏实际交了多少帧，就除以这段时间的秒数。插帧也计入。优先读 RTSS，备用的 PresentMon 也数交帧。浮窗、机箱副屏、存档和实况读口共用同一批数，按采样结束时间对照。确认没有新增帧时显示 0，缺测时浮窗显示 --，接口留空。显卡和 CPU 的占用条在百分比下方，显存和内存的占用条在 MB 数字下方。按 Ctrl+Shift+1 显示、Ctrl+Shift+2 隐藏。部分独占全屏会遮住浮窗，OBS 只抓游戏时可能录不到监控。详见 [游戏监控](DIAGNOSTICS_OPERATIONS.md#游戏左上角监控)。
- **坏了怎么提醒我：** 每晚自动检查采集、入库和备份，结果在实况的自动任务里。看门狗会尝试恢复部分组件并留下状态记录。
- **让 AI 做什么：** 让 AI 按具体时间查卡顿或资源异常，结合采集覆盖与当时负载解释原因，不凭单个阈值定论。
- **突然卡顿或掉帧时按 Ctrl+Win+B。** 后台保存按键前 2 分钟的现场，不弹窗、不切走当前程序。快照放在项目的 `log/stutter-blackbox/`，每次保存只留最新 30 份。让 AI 在项目目录用 `.\.venv\Scripts\python.exe -m diagnostics.stutter_blackbox --latest` 读最近一份。
- **USB 外设掉线时**，让 AI 在项目目录运行 `.\.venv\Scripts\python.exe -m diagnostics.usb_topology_diag`，只读查看哪些设备共用主控、连接速度、供电声明和报错。加 `--json` 可读完整设备树。
- 安装、迁机和恢复见 [快速部署](快速部署.md)；代码结构见 [架构与数据流](ARCHITECTURE.md)，诊断边界见 [诊断操作](DIAGNOSTICS_OPERATIONS.md)。

网站电脑状态看板只维护 `grafana_provisioning/dashboards/website-computer-status.json`。
修改后在项目目录运行 `python -B generate_website_dashboards.py`，同批提交原定义与生成的
`website-computer-status-cpu-gpu.json`（面板 1–4）、`website-computer-status-memory-network.json`（面板 5–6）。
两组保留完整查询、样式和时间设置，只改变看板标识、标题及单列布局；不要单独编辑生成文件。
`python -B generate_website_dashboards.py --check` 只检查输出是否同步，不写文件。
既有 Grafana 文件预置入口加载这三份定义；文件预置不会启用外部共享，共享需通过现役管理员入口单独办理并回读。
