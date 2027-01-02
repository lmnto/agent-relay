[CmdletBinding()]
param(
    [switch]$Background
)

$ErrorActionPreference = 'Stop'
$UiPort = 47121
$BusPort = 47113
$Loopback = '127.0.0.1'
$WorktreeRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$ProjectsRoot = Split-Path -Parent $WorktreeRoot
$DocumentsRoot = Split-Path -Parent $ProjectsRoot
$UserHome = Split-Path -Parent $DocumentsRoot
$BusRoot = Join-Path $ProjectsRoot 'doing-projects\agent-bus'
$Busd = Join-Path $BusRoot 'target\debug\busd.exe'
$Node = Join-Path $env:ProgramFiles 'nodejs\node.exe'
$UiScript = Join-Path $PSScriptRoot 'ui_server.js'
$ActiveConfig = Join-Path $WorktreeRoot 'worker-mailbox-adapter\local\config.json'
if (-not (Test-Path $ActiveConfig)) {
    $ActiveConfig = Join-Path $PSScriptRoot 'config.json'
}
$BusHome = Join-Path $UserHome '.agent-bus'
$BinHome = Join-Path $UserHome 'bin'
$LogHome = Join-Path $BinHome 'logs'
$UiConfig = $ActiveConfig

New-Item -ItemType Directory -Force -Path $LogHome | Out-Null
$null = New-Item -ItemType File -Force -Path (Join-Path $LogHome 'launcher.log')
$LauncherLog = Join-Path $LogHome 'launcher.log'

function Write-LauncherLog {
    param([string]$Message)
    $line = '[{0}] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    Add-Content -LiteralPath $LauncherLog -Value $line -Encoding UTF8
    if (-not $Background) { Write-Host $Message }
}

function Get-LocalPortListeners {
    param([int]$Port)
    $found = @()
    $rows = & (Join-Path $env:SystemRoot 'System32\netstat.exe') -ano -p tcp 2>$null
    foreach ($row in $rows) {
        if ($row -match '^\s*TCP\s+(?<local>\S+):(?<port>\d+)\s+\S+\s+LISTENING\s+(?<pid>\d+)\s*$' -and [int]$Matches.port -eq $Port) {
            $found += [pscustomobject]@{
                Address = $Matches.local.Replace('[', '').Replace(']', '')
                Pid = [int]$Matches.pid
            }
        }
    }
    return $found
}

function Wait-ForLoopbackListener {
    param([int]$Port, [int]$TimeoutSeconds = 8)
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    do {
        $listeners = @(Get-LocalPortListeners -Port $Port)
        if ($listeners.Count -gt 0) {
            foreach ($listener in $listeners) {
                if ($listener.Address -ne $Loopback) {
                    throw "Port $Port is not loopback-only; left the listener unchanged."
                }
            }
            return $listeners[0]
        }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    return $null
}

function Ensure-LoopbackService {
    param(
        [int]$Port,
        [string]$ServiceName,
        [scriptblock]$StartAction
    )
    $listeners = @(Get-LocalPortListeners -Port $Port)
    if ($listeners.Count -gt 0) {
        foreach ($listener in $listeners) {
            if ($listener.Address -ne $Loopback) {
                throw "Port $Port is occupied on a non-loopback address; left it unchanged."
            }
        }
        Write-LauncherLog "$ServiceName already has a loopback listener on $Port; preserved it."
        return
    }

    & $StartAction
    $listener = Wait-ForLoopbackListener -Port $Port
    if (-not $listener) {
        throw "$ServiceName did not open loopback port $Port. See $LogHome for launch logs."
    }
    Write-LauncherLog "$ServiceName started on $Loopback`:$Port (PID $($listener.Pid))."
}

try {
    if (-not (Test-Path $Busd)) { throw "Agent Bus broker executable is missing: $Busd" }
    if (-not (Test-Path $Node)) { throw "Node.js executable is missing: $Node" }
    if (-not (Test-Path $UiScript)) { throw "Agent Relay UI script is missing: $UiScript" }
    if (-not (Test-Path $UiConfig)) { throw 'No local Agent Relay config is available.' }

    Ensure-LoopbackService -Port $BusPort -ServiceName 'Agent Bus' -StartAction {
        if (-not (Test-Path $BusHome)) {
            New-Item -ItemType Directory -Force -Path $BusHome | Out-Null
        }
        $db = Join-Path $BusHome 'history.sqlite'
        $pidFile = Join-Path $BusHome 'busd.pid'
        $outLog = Join-Path $LogHome 'busd.out.log'
        $errLog = Join-Path $LogHome 'busd.err.log'
        $arguments = '--port 47113 --db "{0}" --pid-file "{1}"' -f $db, $pidFile
        Start-Process -FilePath $Busd -ArgumentList $arguments -WorkingDirectory $BusRoot `
            -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog | Out-Null
    }

    Ensure-LoopbackService -Port $UiPort -ServiceName 'Agent Relay UI' -StartAction {
        $outLog = Join-Path $LogHome 'ui-node.out.log'
        $errLog = Join-Path $LogHome 'ui-node.err.log'
        $arguments = '"{0}" --port 47121 --config "{1}"' -f $UiScript, $UiConfig
        Start-Process -FilePath $Node -ArgumentList $arguments -WorkingDirectory $PSScriptRoot `
            -WindowStyle Hidden -RedirectStandardOutput $outLog -RedirectStandardError $errLog | Out-Null
    }

    Write-LauncherLog 'Local-only startup finished. The Relay bridge is intentionally not started by this launcher.'
    if (-not $Background) {
        Start-Process 'http://127.0.0.1:47121/'
    }
    exit 0
}
catch {
    Write-LauncherLog ("Startup failed: " + $_.Exception.Message)
    exit 1
}
