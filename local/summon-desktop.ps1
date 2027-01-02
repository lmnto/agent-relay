<#
  Summon a desktop harness through Windows UI Automation. NEVER moves the mouse.

  -App cue             background: find the "Message Cue" edit, ValuePattern.SetValue,
                       then Invoke the "Send" button. No focus steal, works while you
                       keep using another window. Verified 2027-01-02 (CUE-PONG).
  -App workbuddy|manus  foreground: these composers ignore background SetValue, so the
                       window is activated, the composer focused through UIA, the prompt
                       pasted from the clipboard and Enter pressed (keyboard only).
                       Promo dialogs in Manus are closed by their X button; Upgrade /
                       Claim buttons are never invoked.
  Launches the app through its protocol (cue://, workbuddy-ai://, manus://) when it is
  not running. Prints one JSON line. Exit code 0 only when the prompt was handed over.
#>
param(
  [Parameter(Mandatory = $true)] [ValidateSet('cue', 'workbuddy', 'manus')] [string]$App,
  [Parameter(Mandatory = $true)] [string]$Text,
  [string]$Agent = '',
  [switch]$NoSend,
  [switch]$ClearDraft
)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, System.Windows.Forms
$A = [System.Windows.Automation.AutomationElement]
$T = [System.Windows.Automation.TreeScope]

function Fail($msg) { Write-Output (@{ ok = $false; app = $App; error = $msg } | ConvertTo-Json -Compress); exit 1 }
function Ok($extra) { $o = @{ ok = $true; app = $App; mode = 'background' }; if ($extra) { $extra.GetEnumerator() | ForEach-Object { $o[$_.Key] = $_.Value } }; Write-Output ($o | ConvertTo-Json -Compress); exit 0 }

$map = @{ cue = @{ proc = 'Cue'; protocol = 'cue://'; win = 'Cue' }; workbuddy = @{ proc = 'WorkBuddyAI-app'; protocol = 'workbuddy-ai://'; win = 'WorkBuddy AI' }; manus = @{ proc = 'Manus'; protocol = 'manus://'; win = 'Manus Studio' } }
$m = $map[$App]

function Get-MainWindow {
  $p = Get-Process -Name $m.proc -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 } | Select-Object -First 1
  if (-not $p) { return $null }
  return $A::FromHandle($p.MainWindowHandle)
}
$win = Get-MainWindow
if (-not $win) {
  Start-Process $m.protocol
  $deadline = (Get-Date).AddSeconds(40)
  while ((Get-Date) -lt $deadline -and -not $win) { Start-Sleep -Milliseconds 800; $win = Get-MainWindow }
  if (-not $win) { Fail "$App did not show a window within 40s of launching" }
}
Start-Sleep -Milliseconds 800
$win = Get-MainWindow  # re-resolve: some apps replace their splash window

function Find-All($cond) { $win.FindAll($T::Descendants, $cond) }
function ByName($name) { New-Object System.Windows.Automation.PropertyCondition($A::NameProperty, $name) }
function ByType($t) { New-Object System.Windows.Automation.PropertyCondition($A::ControlTypeProperty, $t) }

if ($App -eq 'cue') {
  if ($Agent) { Start-Process "cue://desktop/app/agents/$Agent"; Start-Sleep -Seconds 2; $win = Get-MainWindow }
  $edit = $null
  foreach ($e in Find-All (ByType ([System.Windows.Automation.ControlType]::Edit))) {
    if ($e.Current.Name -like 'Message Cue*') { $edit = $e; break }
  }
  if (-not $edit) { Fail 'Message Cue edit not found' }
  $vp = $edit.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
  $vp.SetValue($Text)
  Start-Sleep -Milliseconds 500
  if ($NoSend) { Ok @{ typed = $vp.Current.Value.Length } }
  $send = $null
  foreach ($b in Find-All (ByType ([System.Windows.Automation.ControlType]::Button))) { if ($b.Current.Name -eq 'Send') { $send = $b; break } }
  if (-not $send) { Fail 'Send button not found' }
  if (-not $send.Current.IsEnabled) { Fail 'Send button stayed disabled after SetValue' }
  $send.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke()
  Ok @{ typed = $Text.Length; sent = $true }
}

# ---- foreground apps: WorkBuddy, Manus ------------------------------------
# Close promo dialogs by their X: an unnamed Button in the window's top-right band.
# Upgrade / Claim / View plans are named and therefore never match.
function Close-Promos {
  for ($i = 0; $i -lt 3; $i++) {
    $r = $win.Current.BoundingRectangle
    $x = $null
    foreach ($b in Find-All (ByType ([System.Windows.Automation.ControlType]::Button))) {
      $q = $b.Current.BoundingRectangle
      if ($b.Current.Name -eq '' -and $b.Current.IsEnabled -and $q.Width -le 40 -and $q.Height -le 40 -and
          $q.Right -ge ($r.Right - 120) -and $q.Top -ge ($r.Top + 25) -and $q.Top -le ($r.Top + 220)) { $x = $b; break }
    }
    if (-not $x) { return }
    try { $x.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke() } catch { return }
    Start-Sleep -Milliseconds 700
    $script:win = Get-MainWindow
  }
}

# Mode / agent selection before typing, by visible name (Work, Code, Agent, Chat).
if ($Agent) {
  $label = @{ work = 'Work'; code = 'Code'; agent = 'Agent'; chat = 'Chat' }[$Agent]
  if ($label) {
    foreach ($e in Find-All (ByName $label)) {
      $ct = $e.Current.ControlType
      if ($ct -eq [System.Windows.Automation.ControlType]::RadioButton -or $ct -eq [System.Windows.Automation.ControlType]::Button) {
        try { $e.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern).Invoke(); break } catch {}
        try { $e.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select(); break } catch {}
      }
    }
    Start-Sleep -Milliseconds 500
  }
}
if ($App -eq 'manus') { Close-Promos }

# Bring the window forward (keyboard-only input needs it in front).
$pid2 = $win.Current.ProcessId
$ws = New-Object -ComObject WScript.Shell
[void]$ws.AppActivate($pid2)
Start-Sleep -Milliseconds 600

# Find the composer: Manus names it with its placeholder; WorkBuddy's is the large
# unnamed Edit (the file:/// one is the Electron address bar and is skipped).
$composer = $null
foreach ($e in Find-All (ByType ([System.Windows.Automation.ControlType]::Edit))) {
  $n = $e.Current.Name; $v = ''
  try { $v = $e.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value } catch {}
  if ($App -eq 'manus' -and ($n -like 'Assign a task*' -or $v -like 'Assign a task*')) { $composer = $e; break }
  if ($App -eq 'workbuddy' -and $n -eq '' -and $v -notlike 'file://*') { $composer = $e; break }
}
if (-not $composer -and $App -eq 'manus') {
  foreach ($e in Find-All (ByName 'Assign a task or type / for more')) { $composer = $e; break }
}
if (-not $composer) { Fail 'composer not found' }
$composer.SetFocus()
Start-Sleep -Milliseconds 300
if ($ClearDraft) { [System.Windows.Forms.SendKeys]::SendWait('{END}{BACKSPACE}'); Start-Sleep -Milliseconds 200 }
Set-Clipboard -Value $Text
[System.Windows.Forms.SendKeys]::SendWait('^v')
Start-Sleep -Milliseconds 400
if ($NoSend) { Ok @{ mode = 'foreground'; typed = $Text.Length } }
[System.Windows.Forms.SendKeys]::SendWait('{ENTER}')
Ok @{ mode = 'foreground'; typed = $Text.Length; sent = $true }
