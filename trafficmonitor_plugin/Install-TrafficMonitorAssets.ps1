param(
    [Parameter(Mandatory)][string]$InstallDirectory,
    [Parameter(Mandatory)][string]$ConfigDirectory
)

$ErrorActionPreference = 'Stop'
$plugin = Join-Path $InstallDirectory 'plugins'
$skin = Join-Path $InstallDirectory 'skins\TimeAudit'
$source = Join-Path $PSScriptRoot 'TimeAudit'
New-Item -ItemType Directory -Force -Path $plugin, $skin, $ConfigDirectory | Out-Null
Expand-Archive -LiteralPath "$PSScriptRoot\TimeAudit-x64.zip" -DestinationPath $plugin -Force
Copy-Item -LiteralPath "$source\skin.xml" -Destination $skin -Force

Add-Type -AssemblyName System.Drawing
$image = [Drawing.Image]::FromFile("$source\skin-A-v2.png")
try {
    $thumbnail = [Drawing.Bitmap]::new($image, 864, 288)
    try { $thumbnail.Save("$skin\background.png", [Drawing.Imaging.ImageFormat]::Png) }
    finally { $thumbnail.Dispose() }
} finally { $image.Dispose() }
Copy-Item -LiteralPath "$skin\background.png" -Destination "$skin\background_l.png" -Force

$configPath = Join-Path $ConfigDirectory 'config.ini'
$encoding = [Text.UTF8Encoding]::new($false)
$config = ''
if (Test-Path -LiteralPath $configPath) {
    $reader = [IO.StreamReader]::new($configPath, $encoding, $true)
    try { $config = $reader.ReadToEnd(); $encoding = $reader.CurrentEncoding }
    finally { $reader.Dispose() }
}
$defaults = Get-Content -LiteralPath "$PSScriptRoot\config.restore.ini" -Raw
foreach ($section in [regex]::Matches($defaults, '(?ms)^\[([^\]]+)\]\r?\n(.*?)(?=^\[|\z)')) {
    $header = $section.Groups[1].Value
    $existing = [regex]::Match($config, '(?ims)^\[' + [regex]::Escape($header) + '\][^\S\r\n]*(?:\r?\n|$)(.*?)(?=^\[|\z)')
    $body = $existing.Groups[1].Value.TrimEnd("`r", "`n")
    foreach ($line in ($section.Groups[2].Value.Trim() -split '\r?\n')) {
        $key = [regex]::Escape(($line -split '=', 2)[0].Trim())
        $pattern = '(?im)^[ \t]*' + $key + '[ \t]*=[^\r\n]*'
        if ([regex]::IsMatch($body, $pattern)) { $body = [regex]::Replace($body, $pattern, $line) }
        elseif ($body.Length) { $body += "`r`n$line" }
        else { $body = $line }
    }
    $block = "[$header]`r`n$body`r`n`r`n"
    if ($existing.Success) { $config = $config.Remove($existing.Index, $existing.Length).Insert($existing.Index, $block) }
    else { $config = ($config.TrimEnd() + "`r`n`r`n" + $block).TrimStart("`r", "`n") }
}
$pending = "$configPath.$PID.tmp"
try {
    [IO.File]::WriteAllText($pending, $config, $encoding)
    [IO.File]::Move($pending, $configPath, $true)
} finally { [IO.File]::Delete($pending) }
