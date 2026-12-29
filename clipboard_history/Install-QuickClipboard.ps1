#requires -Version 7.2
[CmdletBinding()]
param([string]$InstallRoot = 'E:\Tools\TimeAuditQuickClipboard')

$ErrorActionPreference = 'Stop'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
$binary = Join-Path $InstallRoot 'QuickClipboard.exe'
[void][IO.Directory]::CreateDirectory($InstallRoot)
$sources = 'QuickClipboard.cs','QuickData.cs','QuickActions.cs' | ForEach-Object { Join-Path $PSScriptRoot $_ }
& $compiler /nologo /optimize+ /platform:x64 /target:winexe /codepage:65001 /r:System.Web.Extensions.dll "/out:$binary" @sources
if ($LASTEXITCODE) { throw '快捷剪贴板编译失败' }
Get-Item -LiteralPath $binary
