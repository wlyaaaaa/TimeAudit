#Requires -Version 7.0
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][string]$WallpaperPath)

$ErrorActionPreference = 'Stop'
$session = (Get-Process -Id $PID).SessionId
if ($session -eq 0) { throw 'Wallpaper restart requires an interactive session.' }
$wallpaper = Get-Item -LiteralPath $WallpaperPath
$loaderQuery = "Name='RTSSHooksLoader64.exe' AND SessionId=$session"

function Show-RtssReady {
    # A local, non-activating notice also works when Windows silences notifications during games.
    Add-Type -AssemblyName PresentationFramework
    $notice = [Windows.Markup.XamlReader]::Parse(@'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" Title="RTSS 已就绪"
        ShowActivated="False" ShowInTaskbar="False" Topmost="True" WindowStyle="None"
        ResizeMode="NoResize" SizeToContent="WidthAndHeight" Background="Transparent" AllowsTransparency="True">
    <Border Background="White" CornerRadius="10" Padding="22,15" BorderBrush="#00A650" BorderThickness="2">
        <StackPanel TextBlock.FontFamily="Microsoft YaHei UI">
            <TextBlock FontSize="18" FontWeight="SemiBold" Foreground="#135735">RTSS 已就绪，可以开游戏了</TextBlock>
            <TextBlock Margin="0,6,0,0" FontSize="15" Foreground="#24352D">Ctrl+Shift+1 显示，Ctrl+Shift+2 隐藏</TextBlock>
        </StackPanel>
    </Border>
</Window>
'@)
    $notice.Content.Measure([Windows.Size]::new([double]::PositiveInfinity, [double]::PositiveInfinity))
    $area = [Windows.SystemParameters]::WorkArea
    $notice.Left = $area.Right - $notice.Content.DesiredSize.Width - 24
    $notice.Top = $area.Bottom - $notice.Content.DesiredSize.Height - 24
    $frame = [Windows.Threading.DispatcherFrame]::new()
    $timer = [Windows.Threading.DispatcherTimer]::new()
    $timer.Interval = [timespan]::FromSeconds(5)
    $timer.add_Tick({ $frame.Continue = $false })
    try {
        $notice.Show()
        $timer.Start()
        [Windows.Threading.Dispatcher]::PushFrame($frame)
    } finally { $timer.Stop(); $notice.Close() }
}

# The loader may appear several minutes before the server initializes its mapping.
$notified = $false
$wait = [Diagnostics.Stopwatch]::StartNew()
while ($wait.Elapsed.TotalMinutes -lt 7) {
    # Vendor tasks recreate themselves. Include loaders that start during the wait.
    foreach ($monitor in Get-Process -Name RTSS,RTSSHooksLoader64,MSIAfterburner -ErrorAction SilentlyContinue) {
        try {
            if ($monitor.SessionId -eq $session -and $monitor.PriorityClass -eq 'BelowNormal' -and -not $WhatIfPreference) {
                $monitor.PriorityClass = 'Normal'
            }
        } catch { Write-Warning "Monitor priority unchanged: $_" }
    }
    Start-Sleep -Seconds 2
    try {
        $map = [IO.MemoryMappedFiles.MemoryMappedFile]::OpenExisting('RTSSSharedMemoryV2', [IO.MemoryMappedFiles.MemoryMappedFileRights]::Read)
    } catch [IO.FileNotFoundException] { continue }
    $view = $null
    try {
        $view = $map.CreateViewAccessor(0, 0, [IO.MemoryMappedFiles.MemoryMappedFileAccess]::Read)
        $size, $offset, $count = $view.ReadUInt32(8), $view.ReadUInt32(12), $view.ReadUInt32(16)
        if ($view.ReadUInt32(0) -ne 0x52545353 -or $view.ReadUInt32(4) -lt 0x20005 -or
            $size -lt 284 -or $size -gt 65536 -or $count -lt 1 -or $count -gt 4096 -or
            $offset -lt 72 -or $offset -gt 64MB -or $offset + $size * $count -gt $view.Capacity) { continue }
        $rtss = Get-Process -Name RTSS -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session
        if (-not (Get-CimInstance Win32_Process -Filter $loaderQuery | Where-Object { $_.ParentProcessId -in $rtss.Id })) { continue }
        if (-not $notified -and -not $WhatIfPreference) {
            $notified = $true
            try { Show-RtssReady } catch { Write-Warning "RTSS ready notice failed: $_" }
        }
        $renderer = @(Get-Process -Name $wallpaper.BaseName -ErrorAction SilentlyContinue |
            Where-Object { $_.SessionId -eq $session -and $_.Path -eq $wallpaper.FullName })
        if ($renderer.Count -eq 0) {
            $service = Get-Service -Name 'Wallpaper Engine Service' -ErrorAction SilentlyContinue
            if ($service.StartType -eq 'Manual' -and $service.Status -eq 'Stopped') {
                Write-Verbose 'RTSS ready. Wallpaper Engine is stopped with manual startup.'
                return
            }
            continue
        }
        if ($renderer.Count -gt 1) { throw 'Expected one running Wallpaper Engine renderer in this session.' }
        # An attached renderer may be paused. Do not require a fresh frame to leave it alone.
        for ($i = 0; $i -lt $count; $i++) {
            if ($view.ReadUInt32($offset + $size * $i) -eq $renderer[0].Id) { return }
        }
        break
    } finally {
        if ($view) { $view.Dispose() }
        $map.Dispose()
    }
}
if ($wait.Elapsed.TotalMinutes -ge 7) { throw 'RTSS or renderer not ready within seven minutes. Wallpaper left untouched.' }

# Explorer launches the renderer with the desktop user's normal privileges.
$desktopHandle = 0
$desktop = (New-Object -ComObject Shell.Application).Windows().FindWindowSW(0, 0, 8, [ref]$desktopHandle, 1)
$shell = $desktop.Document.Application
if (-not $shell) { throw 'The interactive desktop is not ready to start Wallpaper Engine.' }
if ($PSCmdlet.ShouldProcess("Wallpaper Engine PID $($renderer[0].Id) in session $session", 'Restart once using -silent')) {
    Stop-Process -InputObject $renderer[0]
    if (-not $renderer[0].WaitForExit(5000)) { throw 'Wallpaper Engine did not exit.' }
    if (-not (Get-Process -Name $wallpaper.BaseName -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session)) {
        $shell.ShellExecute($wallpaper.FullName, '-silent', $wallpaper.DirectoryName, 'open', 0)
    }
}
