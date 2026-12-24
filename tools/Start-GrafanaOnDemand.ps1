param(
    [ValidateSet('Start','Stop','Status')][string]$Action = 'Status',
    [switch]$SkipTunnel
)
$ErrorActionPreference = 'Stop'
$env:PATH += ';C:\Program Files\Docker\Docker\resources\bin'
$config = 'E:\Data\RemoteComputerMCP\cloudflare-tunnel\config.yml'
$dashboard = 'http://127.0.0.1:43000'
$pausedPage = 'http://127.0.0.1:18793'

function Invoke-Docker {
    $result = docker @args
    if ($LASTEXITCODE) { throw "Docker failed: $args" }
    $result
}
function Get-GrafanaState {
    Invoke-Docker ps -a --filter 'name=^/audit-grafana$' --format '{{.State}}'
}
function Set-GrafanaOrigin($target) {
    if ($SkipTunnel -or $target -eq $origin) { return }
    $updated = $text.Remove($match.Index, $match.Length).Insert($match.Index, $target)
    $temp = "$config.$PID.tmp"
    try {
        [IO.File]::WriteAllText($temp, $updated, [Text.UTF8Encoding]::new($false))
        if ([IO.File]::ReadAllText($config) -cne $text) { throw 'Tunnel config changed; retry' }
        [IO.File]::Replace($temp, $config, "$temp.old")
        try { Restart-Service -Name cloudflared -ErrorAction Stop }
        catch {
            [IO.File]::Replace("$temp.old", $config, $temp)
            Start-Service -Name cloudflared
            throw
        }
        Remove-Item -LiteralPath "$temp.old"
    } finally {
        if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
    }
}
if (-not $SkipTunnel) {
    $text = [IO.File]::ReadAllText($config)
    $routes = [regex]::Matches($text, '(?m)^[ \t]*- hostname: grafana\.wly0829\.cn[ \t]*\r?\n[ \t]+service: (http://127\.0\.0\.1:(?:43000|18793))[ \t]*\r?$')
    if ($routes.Count -ne 1) { throw 'Expected exactly one known Grafana tunnel route' }
    $match = $routes[0].Groups[1]
    $origin = $match.Value
}
$state = Get-GrafanaState
if ($Action -ne 'Status' -and $state) {
    # Migrate the existing restart:always container without recreating it.
    if ((Invoke-Docker inspect --format '{{.HostConfig.RestartPolicy.Name}}' audit-grafana) -ne 'no') {
        $null = Invoke-Docker update --restart=no audit-grafana
    }
}
if ($Action -eq 'Start') {
    if (-not $state) {
        $compose = Join-Path (Split-Path $PSScriptRoot) 'docker-compose.yml'
        $null = Invoke-Docker compose -f $compose --profile on-demand up -d --no-deps audit-dashboard
    } elseif ($state -ne 'running') {
        $null = Invoke-Docker start audit-grafana
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        try { $ready = (Invoke-RestMethod "$dashboard/api/health" -TimeoutSec 3).database -eq 'ok' }
        catch { $ready = $false }
        if ($ready) { break }
        if ([DateTime]::UtcNow -ge $deadline) { throw 'Grafana did not become healthy' }
        Start-Sleep -Seconds 1
    } while ($true)
    Set-GrafanaOrigin $dashboard
} elseif ($Action -eq 'Stop') {
    Set-GrafanaOrigin $pausedPage
    if ($state -and $state -notin 'created','exited') { $null = Invoke-Docker stop audit-grafana }
}
if ($Action -ne 'Status') { $state = Get-GrafanaState }
[pscustomobject]@{
    Status = if ([string]$state -in '','created','exited') { 'paused_on_demand' } else { $state }
    Tunnel = if (!$SkipTunnel) { if ($Action -eq 'Start') { $dashboard } elseif ($Action -eq 'Stop') { $pausedPage } else { $origin } }
}
