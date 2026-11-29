# 在 TrafficMonitor 悬浮窗显示 TimeAudit

x64 TrafficMonitor 1.86 插件，从同一 Windows 登录会话的 TimeAudit 读取 12 项实时数据。某项缺测时显示 `--`。

在本目录构建。`$llvm` 指向 LLVM 的 `bin` 目录，`$mingw` 指向 MinGW-w64 的 `x86_64-w64-mingw32` 目录。MinGW-w64 只提供 Windows 头文件和导入库，编译使用 MSVC 的 C++ ABI。

```powershell
$sdk = Join-Path (Get-Location) 'build'
New-Item -ItemType Directory -Force $sdk | Out-Null
$upstream = 'https://raw.githubusercontent.com/zhongyang219/TrafficMonitor/V1.86'
Invoke-WebRequest "$upstream/include/PluginInterface.h" -OutFile "$sdk\PluginInterface.h"
Invoke-WebRequest "$upstream/LICENSE" -OutFile "$sdk\TrafficMonitor-LICENSE"
& "$llvm\clang-cl.exe" /nologo /c /std:c++20 /O2 /utf-8 /GR- /EHs-c- /GS- /Zl /DTIMEAUDIT_NO_CRT_STARTUP /clang:-fno-ms-compatibility "-imsvc$mingw\include" "/I$sdk" "/Fo$sdk\TimeAudit.obj" .\TimeAudit.cpp
& "$llvm\lld-link.exe" /dll /noentry /nodefaultlib "/out:$sdk\TimeAudit.dll" "$sdk\TimeAudit.obj" "$mingw\lib\libkernel32.a" "$mingw\lib\libmsvcrt.a"
```

恢复时退出 TrafficMonitor，把构建生成的 `TimeAudit.dll` 和 `TrafficMonitor-LICENSE` 复制到其 `plugins`，把随附的 `TimeAudit` 文件夹复制到其 `skins`，生成下列两张背景图，再把 `config.restore.ini` 中的两项合并到 `%APPDATA%\TrafficMonitor\config.ini` 的 `[config]` 后启动。

在复制过去的 `skins\TimeAudit` 目录运行以下命令（需要 Python 和 Pillow）。同一张图用于两种窗口状态，保持 432×144 逻辑尺寸。

```powershell
python -c "from PIL import Image; Image.open('skin-A-v2.png').resize((864, 288), Image.Resampling.LANCZOS).save('background.png')"
Copy-Item -LiteralPath background.png -Destination background_l.png
```

更换背景时替换两张 PNG，调整文字位置时修改 `skin.xml` 中的 `layout_s` 和 `layout_l`，重启生效。
