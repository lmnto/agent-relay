<#
  One-click: start the dispatcher (loopback 127.0.0.1:47140) if it is not already
  listening, then open it in the default browser. Safe to re-run.
  Stops nothing. Use -NoBrowser to only ensure it is running.
#>
param([int]$Port = 47140, [switch]$NoBrowser)
$ErrorActionPreference = 'Continue'
$here = Split-Path $PSScriptRoot -Parent
$py = "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\pythonw.exe"
if (-not (Test-Path $py)) { $py = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source }
if (-not $py) { $py = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
if (-not $py) { throw "no python found" }

$listening = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
  Where-Object { $_.LocalAddress -eq '127.0.0.1' }
if (-not $listening) {
  $log = Join-Path $env:USERPROFILE ".agent-relay\dispatcher.log"
  New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
  if ($py -like '*pythonw*') {
    Start-Process -FilePath $py -ArgumentList "local\dispatcher.py --port $Port" -WorkingDirectory $here -WindowStyle Hidden
  } else {
    Start-Process -FilePath $py -ArgumentList "local\dispatcher.py --port $Port" -WorkingDirectory $here -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err"
  }
  $deadline = (Get-Date).AddSeconds(15)
  while ((Get-Date) -lt $deadline -and -not (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)) { Start-Sleep -Milliseconds 400 }
}
$url = "http://127.0.0.1:$Port/"
if (-not $NoBrowser) { Start-Process $url }
Write-Output $url
