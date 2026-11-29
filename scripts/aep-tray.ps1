#Requires -Version 7.0
<#!
.SYNOPSIS
AEP tray controller: a standard-looking system-tray application.

.DESCRIPTION
Hidden WinForms message loop + NotifyIcon with a dedicated ICO resource, a
Chinese context menu, startup balloon tip, single-instance mutex and a timer
that refreshes service status. No console window, no taskbar tile. Start/Stop
reuse the installer/uninstaller scripts via the UAC bootstrap; the tray never
invents its own privilege path and never sends desktop input.

UI strings live in a UTF-8 JSON sidecar because non-ASCII literals do not
survive every host code page; this file itself stays ASCII-only.
#>
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$coordRoot = Join-Path $repoRoot 'coordination'
$runtimeRoot = Join-Path $coordRoot 'runtime'
$startupReceipt = Join-Path $runtimeRoot 'aep-tray-startup.json'
$iconDir = Join-Path $repoRoot 'assets'
$taskName = 'AEP-CoreHost'
$heartbeat = Join-Path $coordRoot 'runtime' 'aep-core-host.heartbeat.json'
$maxAgeSeconds = 90

function Write-TrayStartupReceipt([string]$Status, [string]$Detail = '') {
  try {
    [ordered]@{
      schema = 'aep-tray-startup-v1'
      status = $Status
      at = [DateTimeOffset]::UtcNow.ToString('o')
      pid = $PID
      apartment_state = [System.Threading.Thread]::CurrentThread.ApartmentState.ToString()
      detail = $Detail
    } | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $startupReceipt -Encoding utf8
  } catch {
    # A diagnostic receipt must not hide the original tray failure.
  }
}

trap {
  Write-TrayStartupReceipt -Status 'FAILED' -Detail $_.Exception.Message
  exit 1
}

if ([System.Threading.Thread]::CurrentThread.ApartmentState -ne [System.Threading.ApartmentState]::STA) {
  throw 'AEP tray requires an STA PowerShell host.'
}

Write-TrayStartupReceipt -Status 'STARTING'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$stringsPath = Join-Path $PSScriptRoot 'aep-tray.strings.json'
$UI = Get-Content -LiteralPath $stringsPath -Raw -Encoding utf8 | ConvertFrom-Json
$iconNormal = Join-Path $iconDir 'aep-tray.ico'
$iconOnline = Join-Path $iconDir 'aep-tray-online.ico'
$iconOffline = Join-Path $iconDir 'aep-tray-offline.ico'

# Single instance: a second double-click exits silently instead of stacking
# two tray icons with competing menus.
$mutexName = 'Local\AEP-Tray-Controller-SingleInstance'
$createdNew = $false
$mutex = New-Object System.Threading.Mutex($true, $mutexName, [ref]$createdNew)
if (-not $createdNew) {
  $mutex.Dispose()
  exit 0
}

function Get-IconPath($label) {
  $path = switch ($label) {
    'CORE_HEALTHY' { $iconOnline }
    'NOT_INSTALLED' { $iconOffline }
    default { $iconOffline }
  }
  if (-not (Test-Path -LiteralPath $path)) { $path = $iconNormal }
  return $path
}

function Test-FreshHeartbeat([datetimeoffset]$now) {
  if (-not (Test-Path -LiteralPath $heartbeat)) { return $false }
  try {
    $row = Get-Content -LiteralPath $heartbeat -Raw | ConvertFrom-Json
    $stamp = [DateTimeOffset]::Parse($row.completed_at)
    $ageSeconds = ($now - $stamp).TotalSeconds
    # A clock-skewed future heartbeat is not freshness evidence.  Treat it as
    # unknown rather than letting a stale/dead host appear healthy forever.
    return ($ageSeconds -ge 0) -and ($ageSeconds -le $maxAgeSeconds) -and ($row.status -eq 'CYCLE_COMPLETED')
  } catch { return $false }
}

function Test-ScheduledTaskRegistered([string]$Name) {
  # PowerShell 7 installations frequently do not expose the ScheduledTasks
  # module.  `schtasks.exe /Query` is present on supported Windows versions,
  # locale-independent through its exit code, and does not alter the task.
  try {
    & schtasks.exe /Query /TN $Name 2>$null | Out-Null
    return ($LASTEXITCODE -eq 0)
  } catch {
    return $false
  }
}

function Get-HostStatus {
  if (-not (Test-ScheduledTaskRegistered $taskName)) {
    return @{ label = 'NOT_INSTALLED'; ok = $false; detail = $UI.detail_missing }
  }
  $fresh = Test-FreshHeartbeat ([DateTimeOffset]::UtcNow)
  $detail = if ($fresh) { $UI.detail_live } else { $UI.detail_stale }
  # This tray observes the durable Core coordination process only.  It does
  # not assert DesktopHost health or any original-session delivery outcome.
  return @{ label = $(if ($fresh) { 'CORE_HEALTHY' } else { 'CORE_STALE' });
            ok = $fresh; detail = "TASK_REGISTERED - $detail" }
}

function Invoke-Elevated([string]$script, [string[]]$params) {
  $quoted = '"' + $script.Replace('"', '`"') + '"'
  $argList = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $quoted) + $params
  $pwsh = (Get-Process -Id $PID).Path
  $proc = Start-Process -FilePath $pwsh -ArgumentList $argList -Verb RunAs -Wait -PassThru
  return $proc.ExitCode
}

$icon = New-Object System.Windows.Forms.NotifyIcon
$icon.Icon = New-Object System.Drawing.Icon((Get-IconPath 'NOT_INSTALLED'))
$icon.Visible = $true
Write-TrayStartupReceipt -Status 'RUNNING'

$menu = New-Object System.Windows.Forms.ContextMenuStrip
$statusItem = $menu.Items.Add($UI.menu_status)
$statusItem.Enabled = $false
$menu.Items.Add('-') | Out-Null

$startItem = $menu.Items.Add($UI.menu_install)
$startItem.Add_Click({
  $code = Invoke-Elevated (Join-Path $repoRoot 'scripts' 'install-aep-service.ps1') @()
  [System.Windows.Forms.MessageBox]::Show(
    ($UI.msg_install -f $code), $UI.title, 'OK', 'Information')
  Refresh-Status
}.GetNewClosure())

$stopItem = $menu.Items.Add($UI.menu_stop)
$stopItem.Add_Click({
  $code = Invoke-Elevated (Join-Path $repoRoot 'scripts' 'uninstall-aep-service.ps1') @()
  [System.Windows.Forms.MessageBox]::Show(
    ($UI.msg_stop -f $code), $UI.title, 'OK', 'Information')
  Refresh-Status
}.GetNewClosure())

$menu.Items.Add('-') | Out-Null
$receiptItem = $menu.Items.Add($UI.menu_receipt)
$receiptItem.Add_Click({
  $receipt = Join-Path $coordRoot 'runtime' 'aep-service-install.receipt.json'
  if (Test-Path -LiteralPath $receipt) { Start-Process -FilePath 'notepad.exe' -ArgumentList $receipt }
  else { [System.Windows.Forms.MessageBox]::Show($UI.msg_no_receipt, $UI.title) }
}.GetNewClosure())

$aboutItem = $menu.Items.Add($UI.menu_about)
$aboutItem.Add_Click({
  [System.Windows.Forms.MessageBox]::Show(
    ($UI.msg_about -f $UI.version), $UI.title, 'OK', 'Information')
}.GetNewClosure())

$menu.Items.Add('-') | Out-Null
$exitItem = $menu.Items.Add($UI.menu_exit)
$exitItem.Add_Click({
  $icon.Visible = $false
  $icon.Dispose()
  [System.Windows.Forms.Application]::Exit()
}.GetNewClosure())

$icon.ContextMenuStrip = $menu

function Refresh-Status {
  $s = Get-HostStatus
  $statusItem.Text = "$($UI.menu_status): $($UI.label_prefix) $($s.label)"
  $icon.Text = "$($UI.title) $($UI.version) - $($s.label)"
  $path = Get-IconPath $s.label
  if ($path -ne $script:lastIconPath) {
    $previous = $icon.Icon
    $icon.Icon = New-Object System.Drawing.Icon($path)
    $script:lastIconPath = $path
    if ($previous) { $previous.Dispose() }
  }
}
Refresh-Status

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 15000
$timer.Add_Tick({ Refresh-Status }.GetNewClosure())
$timer.Start()

$icon.Add_DoubleClick({
  $s = Get-HostStatus
  [System.Windows.Forms.MessageBox]::Show(
    "$($UI.title) $($UI.version)`n$($UI.label_prefix): $($s.label)`n$($s.detail)", $UI.title)
}.GetNewClosure())

# Startup balloon: tell the user the app is in the tray, not gone.
$icon.ShowBalloonTip(5000, $UI.title, $UI.balloon_started,
  [System.Windows.Forms.ToolTipIcon]::Info)

try {
  [System.Windows.Forms.Application]::Run()
} finally {
  $timer.Stop()
  $timer.Dispose()
  $icon.Visible = $false
  $icon.Dispose()
  $menu.Dispose()
  $mutex.Dispose()
}
