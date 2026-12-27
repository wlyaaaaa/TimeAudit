# 在 TrafficMonitor 悬浮窗显示 TimeAudit

x64 TrafficMonitor 1.86 插件，从同一 Windows 登录会话的 TimeAudit 读取 12 项实时数据。某项缺测时显示 `--`。上传、下载为[公网速率估计](../ARCHITECTURE.md)，按物理网卡实收实发扣掉局域网流量。换卡或唤醒后需要两次读数才能算出速度。第三行依次是显卡核心频率、板卡功耗、显存频率。若这三项长期缺测而温度正常，先核实 [TimeAudit 的显卡采集](../ARCHITECTURE.md) 和共享内存里的对应字段。

在本目录构建。`$llvm` 指向 LLVM 的 `bin` 目录，`$mingw` 指向 MinGW-w64 的 `x86_64-w64-mingw32` 目录。MinGW-w64 只提供 Windows 头文件和导入库，编译使用 MSVC 的 C++ ABI。

```powershell
$sdk = Join-Path (Get-Location) 'build'
New-Item -ItemType Directory -Force $sdk | Out-Null
$upstream = 'https://raw.githubusercontent.com/zhongyang219/TrafficMonitor/V1.86'
Invoke-WebRequest "$upstream/include/PluginInterface.h" -OutFile "$sdk\PluginInterface.h"
Invoke-WebRequest "$upstream/LICENSE" -OutFile "$sdk\TrafficMonitor-LICENSE"
& "$llvm\clang-cl.exe" /nologo /c /std:c++20 /O2 /utf-8 /GR- /EHs-c- /GS- /Zl /DTIMEAUDIT_NO_CRT_STARTUP /clang:-fno-ms-compatibility "-imsvc$mingw\include" "/I$sdk" "/Fo$sdk\TimeAudit.obj" .\TimeAudit.cpp
& "$llvm\lld-link.exe" /dll /noentry /nodefaultlib "/out:$sdk\TimeAudit.dll" "$sdk\TimeAudit.obj" "$mingw\lib\libkernel32.a" "$mingw\lib\libmsvcrt.a"
Compress-Archive -Path "$sdk\TimeAudit.dll", "$sdk\TrafficMonitor-LICENSE" -DestinationPath .\TimeAudit-x64.zip -Force
```

恢复时退出 TrafficMonitor，在本目录运行以下命令后再启动。脚本从仓库安装 x64 插件及其上游许可、皮肤和设置，窗口使用 432×144 逻辑尺寸与 9 号字。

```powershell
pwsh -NoProfile -File .\Install-TrafficMonitorAssets.ps1 -InstallDirectory E:\Software\TrafficMonitor -ConfigDirectory "$env:APPDATA\TrafficMonitor"
```

恢复脚本将透明 PNG 原样用于两种窗口布局，TrafficMonitor 按窗口尺寸缩放并保留圆角外的透明区域。更换背景时更新皮肤目录的原图与安装脚本的来源，调整文字位置时修改 `skin.xml` 中的 `layout_s` 和 `layout_l`，重装并重启生效。
