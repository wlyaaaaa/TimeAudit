# TimeAudit

- **这是什么：** 记录这台 Windows 电脑的硬件、进程、窗口使用、活动状态和游戏帧率，供事后回看卡顿与使用时间。剪贴板历史单独存放，在这台电脑的开始菜单打开「TimeAudit 剪贴板历史」。
- **我怎么用：** 打开本机 Grafana `http://localhost:43000` 看图；各面板怎么读见 [使用手册](使用手册.md)。
- **游戏左上角监控**默认显示。所有游戏共用透明浮窗，普通画面和 HDR 画面使用相同配色。顶部是游戏 FPS、图形接口和北京时间。浮窗、机箱副屏和 TimeAudit 提供给实况的新版接口（带 fps_basis）优先按 RTSS 最近一秒收到的帧数计算，插帧也计入。没有可用的 RTSS 计数时，沿用 PresentMon 的显示计数。各处刷新时间可能不同。缺测时浮窗显示 --，接口留空。网页是否使用新版接口取决于网站版本。显卡和 CPU 的占用条在百分比下方，显存和内存的占用条在 MB 数字下方。按 Ctrl+Shift+1 显示、Ctrl+Shift+2 隐藏。部分独占全屏会遮住浮窗，OBS 只抓游戏时可能录不到监控。详见 [游戏监控](DIAGNOSTICS_OPERATIONS.md#游戏左上角监控)。
- **坏了怎么提醒我：** 每晚自动检查采集、入库和备份，结果在实况的自动任务里。看门狗会尝试恢复部分组件并留下状态记录。
- **让 AI 做什么：** 让 AI 按具体时间查卡顿或资源异常，结合采集覆盖与当时负载解释原因，不凭单个阈值定论。
- 安装、迁机和恢复见 [快速部署](快速部署.md)；代码结构见 [架构与数据流](ARCHITECTURE.md)，诊断边界见 [诊断操作](DIAGNOSTICS_OPERATIONS.md)。

网站电脑状态看板只维护 `grafana_provisioning/dashboards/website-computer-status.json`。
修改后在项目目录运行 `python -B generate_website_dashboards.py`，同批提交原定义与生成的
`website-computer-status-cpu-gpu.json`（面板 1–4）、`website-computer-status-memory-network.json`（面板 5–6）。
两组保留完整查询、样式和时间设置，只改变看板标识、标题及单列布局；不要单独编辑生成文件。
`python -B generate_website_dashboards.py --check` 只检查输出是否同步，不写文件。
既有 Grafana 文件预置入口加载这三份定义；文件预置不会启用外部共享，共享需通过现役管理员入口单独办理并回读。
