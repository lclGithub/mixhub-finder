$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$autoDir = Join-Path $env:LOCALAPPDATA 'mixhub-finder-autostart'
New-Item -ItemType Directory -Force -Path $autoDir | Out-Null
Copy-Item (Join-Path $root 'start-finder-hidden.cmd') (Join-Path $autoDir 'start-finder-hidden.cmd') -Force

$vbs = @"
Set s = CreateObject("WScript.Shell")
s.Run """$autoDir\start-finder-hidden.cmd""", 0, False
"@
$startup = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\Startup'
Set-Content -Path (Join-Path $startup 'MixHubFinder.vbs') -Value $vbs -Encoding ASCII
Write-Host "autostart installed: $(Join-Path $startup 'MixHubFinder.vbs')"
& (Join-Path $autoDir 'start-finder-hidden.cmd')
