#Requires -Version 7.0
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][string]$WallpaperPath)

$ErrorActionPreference = 'Stop'
$session = (Get-Process -Id $PID).SessionId
if ($session -eq 0) { throw 'Wallpaper restart requires an interactive session.' }
$wallpaper = Get-Item -LiteralPath $WallpaperPath
$loaderQuery = "Name='RTSSHooksLoader64.exe' AND SessionId=$session"

if (-not (Get-CimInstance Win32_Process -Filter $loaderQuery)) {
    $eventName = 'RTSSHooksLoaderStarted'
    $query = "SELECT * FROM Win32_ProcessStartTrace WHERE ProcessName='RTSSHooksLoader64.exe' AND SessionID=$session"
    Register-CimIndicationEvent -Query $query -SourceIdentifier $eventName | Out-Null
    try {
        # Subscribe first so a loader starting during discovery is also observed.
        if (-not (Get-CimInstance Win32_Process -Filter $loaderQuery) -and
            -not (Wait-Event -SourceIdentifier $eventName -Timeout 90)) {
            throw 'RTSS 64-bit hook loader did not start in this session.'
        }
    } finally {
        Unregister-Event -SourceIdentifier $eventName
        Remove-Event -SourceIdentifier $eventName -ErrorAction SilentlyContinue
    }
}
Start-Sleep -Seconds 3
$rtss = Get-Process -Name RTSS -ErrorAction SilentlyContinue | Where-Object SessionId -eq $session
if (-not (Get-CimInstance Win32_Process -Filter $loaderQuery | Where-Object { $_.ParentProcessId -in $rtss.Id })) {
    throw 'RTSS and its 64-bit hook loader are not running together in this session.'
}

$renderer = @(Get-Process -Name $wallpaper.BaseName -ErrorAction SilentlyContinue |
    Where-Object { $_.SessionId -eq $session -and $_.Path -eq $wallpaper.FullName })
if ($renderer.Count -ne 1) { throw 'Expected one running Wallpaper Engine renderer in this session.' }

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
