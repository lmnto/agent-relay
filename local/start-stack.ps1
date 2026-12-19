<#
  One-command local stack start (idempotent): busd, relay daemon, project
  view UI (47121), bus relay bridge, bus listen stream shim.
  Safe to re-run: anything already running is left alone.
  Logs over 5MB in ~/.agent-relay and ~/.agent-bus are truncated first.
  busd gets no autostart entry (agent-bus design rule); this is manual.
#>
$ErrorActionPreference = 'Continue'
$wt = Split-Path $PSScriptRoot -Parent
$busDir = Join-Path (Split-Path $wt -Parent) "doing-projects\agent-bus\target\debug"
if (-not (Test-Path "$busDir\busd.exe")) {
  $busDir = Join-Path $env:USERPROFILE "Documents\antigravity_projects\doing-projects\agent-bus\target\debug"
}
$py = "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\python.exe"
if (-not (Test-Path $py)) { $py = "python3" }

function Test-Running($needle) {
  $hits = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like "*$needle*" }
  return [bool]$hits
}
function Trim-Logs($dir) {
  Get-ChildItem $dir -Filter *.log -ErrorAction SilentlyContinue |
    Where-Object { $_.Length -gt 5MB } |
    ForEach-Object { Clear-Content $_.FullName; Write-Host "truncated $($_.Name)" }
}
Trim-Logs "$env:USERPROFILE\.agent-relay"
Trim-Logs "$env:USERPROFILE\.agent-bus"

if (-not (Test-Running "busd.exe")) {
  Start-Process -FilePath "$busDir\busd.exe" -ArgumentList @("--port","47113","--db","$env:USERPROFILE\.agent-bus\history.sqlite") -WindowStyle Hidden
  Write-Host "busd started"
}
if (-not (Test-Running "daemon.py*config")) {
  Start-Process -FilePath $py -ArgumentList @("-u","local\daemon.py","--config","local\config.json") -WorkingDirectory $wt -RedirectStandardOutput "$env:USERPROFILE\.agent-relay\daemon.log" -RedirectStandardError "$env:USERPROFILE\.agent-relay\daemon.err.log" -WindowStyle Hidden
  Write-Host "daemon started"
}
if (-not (Test-Running "ui_server.py")) {
  Start-Process -FilePath $py -ArgumentList @("-u","local\ui_server.py","--config","local\config.json","--port","47121") -WorkingDirectory $wt -RedirectStandardOutput "$env:USERPROFILE\.agent-relay\ui.log" -RedirectStandardError "$env:USERPROFILE\.agent-relay\ui.err.log" -WindowStyle Hidden
  Write-Host "ui started (http://127.0.0.1:47121/)"
}
if (-not (Test-Running "bus_relay_bridge.py")) {
  Start-Process -FilePath $py -ArgumentList @("-u","local\bus_relay_bridge.py","--config","local\config.json") -WorkingDirectory $wt -RedirectStandardOutput "$env:USERPROFILE\.agent-relay\bridge.log" -RedirectStandardError "$env:USERPROFILE\.agent-relay\bridge.err.log" -WindowStyle Hidden
  Write-Host "bridge started"
}
$shim = "$env:USERPROFILE\.agent-bus\stream-inject.cmd"
$roots = Split-Path (Split-Path $wt -Parent) -Parent
$bridgePy = Join-Path $roots "doing-projects\agent-bus-wt\opencode-bus-bridge\tools\opencode-bus-bridge.py"
if (-not (Test-Path $bridgePy)) {
  $bridgePy = Join-Path $env:USERPROFILE "Documents\antigravity_projects\doing-projects\agent-bus-wt\opencode-bus-bridge\tools\opencode-bus-bridge.py"
}
if (Test-Path $bridgePy) {
  $cfgSid = (Get-Content "$wt\local\config.json" -Raw | ConvertFrom-Json).current_session_id
  "@echo off`r`n$py -u `"$bridgePy`" --session-id $cfgSid" | Out-File -Encoding ascii $shim
  $listenRunning = Get-CimInstance Win32_Process |
    Where-Object { $_.Name -eq 'bus.exe' -and $_.CommandLine -like '*listen*' }
  if (-not $listenRunning) {
    Start-Process -FilePath "$busDir\bus.exe" -ArgumentList @("listen","--room","#muse:verify","--exec",$shim) -WindowStyle Hidden -RedirectStandardOutput "$env:USERPROFILE\.agent-bus\listen.out.log" -RedirectStandardError "$env:USERPROFILE\.agent-bus\listen.err.log"
    Write-Host "bus listener started (#muse:verify -> session $cfgSid)"
  }
}
$httpRunning = Get-CimInstance Win32_Process |
  Where-Object { $_.Name -eq 'bus.exe' -and $_.CommandLine -like '*http*' -and $_.CommandLine -like '*47115*' }
$tokFile = "$env:USERPROFILE\.agent-bus\http-muse-verify.token"
if (-not $httpRunning -and (Test-Path $tokFile)) {
  $tok = (Get-Content $tokFile -Raw).Trim()
  Start-Process -FilePath "$busDir\bus.exe" -ArgumentList @("http","--room","#muse:verify","--http-port","47115","--token",$tok) -WindowStyle Hidden -RedirectStandardOutput "$env:USERPROFILE\.agent-bus\http-muse-verify.log" -RedirectStandardError "$env:USERPROFILE\.agent-bus\http-muse-verify.err.log"
  Write-Host "bus http page started (47115, #muse:verify)"
}
$tgRunning = Get-CimInstance Win32_Process |
  Where-Object { $_.Name -eq 'bus.exe' -and $_.CommandLine -like '*telegram*' }
$tgTokFile = "$env:USERPROFILE\.agent-bus\telegram.token"
if (-not $tgRunning -and (Test-Path $tgTokFile)) {
  Start-Process -FilePath "$busDir\bus.exe" -ArgumentList @("telegram","--room","#muse:verify","--chat=-5312549577","--token-file",$tgTokFile) -WindowStyle Hidden -RedirectStandardOutput "$env:USERPROFILE\.agent-bus\telegram-bridge.log" -RedirectStandardError "$env:USERPROFILE\.agent-bus\telegram-bridge.err.log"
  Write-Host "telegram bridge started (chat -5312549577 <-> #muse:verify)"
}
Write-Host "stack OK"
