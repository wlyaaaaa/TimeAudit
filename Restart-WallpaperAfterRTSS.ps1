#Requires -Version 7.0
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][string]$WallpaperPath)

$ErrorActionPreference = 'Stop'
$session = (Get-Process -Id $PID).SessionId
if ($session -eq 0) { throw 'Wallpaper restart requires an interactive session.' }
$wallpaper = Get-Item -LiteralPath $WallpaperPath
$loaderQuery = "Name='RTSSHooksLoader64.exe' AND SessionId=$session"

# The loader may appear several minutes before the server initializes its mapping.
$wait = [Diagnostics.Stopwatch]::StartNew()
while ($wait.Elapsed.TotalMinutes -lt 7) {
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
        $renderer = @(Get-Process -Name $wallpaper.BaseName -ErrorAction SilentlyContinue |
            Where-Object { $_.SessionId -eq $session -and $_.Path -eq $wallpaper.FullName })
        if ($renderer.Count -eq 0) { continue }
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
