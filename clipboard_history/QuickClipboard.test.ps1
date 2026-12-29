#requires -Version 7.2
[CmdletBinding()]
param(
    [string]$OutDir = ''
)

$ErrorActionPreference = 'Stop'
$sourceDir = Join-Path $PSScriptRoot 'ecopaste'
$go = (Get-Command go -ErrorAction Stop).Source

$windowsPackages = @(
    './cmd/...',
    './internal/atomicfile',
    './internal/autostart',
    './internal/backup',
    './internal/boundedcache',
    './internal/cachecleanup',
    './internal/clipboard',
    './internal/database',
    './internal/desktopapp',
    './internal/desktopui',
    './internal/i18n',
    './internal/legacyimport',
    './internal/logging',
    './internal/menu',
    './internal/native/windows',
    './internal/presentation',
    './internal/settings',
    './internal/shortcut',
    './internal/sound',
    './internal/sourceapp',
    './internal/storage',
    './internal/update'
)

$createdTemp = $false
if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $OutDir = Join-Path ([IO.Path]::GetTempPath()) ('QuickClipboard-test-' + [guid]::NewGuid().ToString('N'))
    $createdTemp = $true
}
$installDir = [IO.Directory]::CreateDirectory($OutDir).FullName
$prevCgo = $env:CGO_ENABLED

Push-Location $sourceDir
try {
    $env:CGO_ENABLED = '0'
    Write-Host '[1/3] go vet (22 Windows packages)...'
    & $go vet @windowsPackages
    if ($LASTEXITCODE) { throw 'go vet 失败' }

    Write-Host '[2/3] go test -count=1 (22 Windows packages)...'
    & $go test -count=1 @windowsPackages
    if ($LASTEXITCODE) { throw 'go test 失败' }

    Write-Host "[3/3] Install-QuickClipboard.ps1 -> $installDir ..."
    $built = & (Join-Path $PSScriptRoot 'Install-QuickClipboard.ps1') -InstallRoot $installDir
    if (-not $built -or -not (Test-Path -LiteralPath $built.FullName) -or $built.Length -le 0) {
        throw '快捷剪贴板编译产物缺失'
    }
    Write-Host "PASS: built $($built.FullName) ($($built.Length) bytes)"
} finally {
    if ($null -eq $prevCgo) { Remove-Item Env:CGO_ENABLED -ErrorAction SilentlyContinue } else { $env:CGO_ENABLED = $prevCgo }
    Pop-Location
    if ($createdTemp -and (Test-Path -LiteralPath $installDir)) {
        Remove-Item -LiteralPath $installDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
