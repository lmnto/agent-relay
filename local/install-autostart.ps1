<#
  Registers "AgentRelayDaemon": Windows logon scheduled task that runs the
  relay daemon from this repo worktree with restart-on-failure.
  Does not touch pairing/token config. Safe to re-run (replaces the task).
  Note: the daemon is also running manually now — this task only fires at
  next logon; do not start it manually while a manual instance is running
  (two claimants would race). Remove with Unregister-ScheduledTask.
#>
$ErrorActionPreference = 'Stop'
$wt = Split-Path $PSScriptRoot -Parent
$python = Get-Command python.exe -ErrorAction SilentlyContinue
if (-not $python) { throw "python.exe not found on PATH" }
$pyExe = $python.Source
# Prefer the real CPython exe over the WindowsApps shim when available.
# pythonw.exe is the GUI-subsystem build: no console, so Task Scheduler never
# pops a Windows Terminal window at logon.
$candW = "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\pythonw.exe"
$cand = "$env:LOCALAPPDATA\Python\pythoncore-3.14-64\python.exe"
if (Test-Path $candW) { $pyExe = $candW } elseif (Test-Path $cand) { $pyExe = $cand }

$action = New-ScheduledTaskAction -Execute $pyExe `
  -Argument "local\daemon.py --config local\config.json" -WorkingDirectory $wt
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName "AgentRelayDaemon" -Action $action -Trigger $trigger `
  -Settings $settings -Description "agent-relay local daemon (feat/local-daemon)" -Force | Out-Null
Get-ScheduledTask -TaskName "AgentRelayDaemon" |
  Select-Object TaskName, State
Write-Host "Registered AgentRelayDaemon (logon, restart 3x1min). Python: $pyExe  Workdir: $wt"
