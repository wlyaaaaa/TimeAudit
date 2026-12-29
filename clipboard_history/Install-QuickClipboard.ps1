#requires -Version 7.2
[CmdletBinding()]
param([string]$InstallRoot = 'E:\Tools\TimeAuditQuickClipboard')

$ErrorActionPreference = 'Stop'
$sourceDir = Join-Path $PSScriptRoot 'ecopaste'
$binary = Join-Path $InstallRoot 'QuickClipboard.exe'
[void][IO.Directory]::CreateDirectory($InstallRoot)
$go = (Get-Command go -ErrorAction Stop).Source
$ldflags = '-H=windowsgui -X github.com/nsgo-dev/nsgo/core.appID=com.timeaudit.quick-clipboard -X github.com/nsgo-dev/nsgo/core.appName=QuickClipboard -X github.com/nsgo-dev/nsgo/core.appVersion=2.4.1 -X github.com/nsgo-dev/nsgo/core.appRelease=1'
$prevCgo = $env:CGO_ENABLED
Push-Location $sourceDir
try {
    $env:CGO_ENABLED = '0'
    & $go build -ldflags $ldflags -o $binary ./cmd/ecopaste
    if ($LASTEXITCODE) { throw '快捷剪贴板编译失败' }
} finally {
    if ($null -eq $prevCgo) { Remove-Item Env:CGO_ENABLED -ErrorAction SilentlyContinue } else { $env:CGO_ENABLED = $prevCgo }
    Pop-Location
}
Get-Item -LiteralPath $binary
