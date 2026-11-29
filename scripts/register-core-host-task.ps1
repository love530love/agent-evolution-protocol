#Requires -Version 7.0
<#!
.SYNOPSIS
Registers the non-interactive AEP Core Host as a single long-lived task.

.DESCRIPTION
The default task runs at the current user's logon.  This is deliberate: a
mapped project drive is often invisible to SYSTEM, and a task that starts but
cannot import AEP is not a dependable control plane.  Use -RunAsSystem only
when the repository path is on a local fixed drive and an Administrator is
performing the deployment.  Core Host never performs GUI actions in either
mode; real desktop work remains the per-user AEP-DesktopHost task.
#>
param(
  [string]$TaskName = 'AEP-CoreHost',
  [int]$IntervalSeconds = 30,
  [string]$CoordRoot = '',
  [string]$BridgeRoot = '',
  [switch]$RunAsSystem,
  # 0 = no execution time limit (PT0S).  A positive value is the explicit bound
  # in hours.  The previous hard-coded 23h cut a long-lived host off before the
  # next overnight watch window, so the default must never truncate.
  [int]$ExecutionTimeLimitHours = 0,
  [switch]$Register,
  [switch]$Start
)

$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
if (-not $CoordRoot) { $CoordRoot = Join-Path $repoRoot 'coordination' }
if (-not $BridgeRoot) { $BridgeRoot = $CoordRoot }
$coordRoot = [IO.Path]::GetFullPath($CoordRoot)
$bridgeRoot = [IO.Path]::GetFullPath($BridgeRoot)
$pwsh = (Get-Command pwsh.exe -ErrorAction Stop).Source
$launcher = Join-Path $repoRoot 'scripts\aep-core-host.ps1'
$taskLauncher = Join-Path $repoRoot 'scripts\run-aep-core-host.cmd'

if ($RunAsSystem) {
  $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($repoRoot))
  if ($drive.DriveType -ne [IO.DriveType]::Fixed) {
    throw "-RunAsSystem requires a local fixed repository drive; $repoRoot is $($drive.DriveType). Use the default logon task or relocate the repository."
  }
}

$quotedLauncher = '"' + $launcher.Replace('"', '`"') + '"'
$quotedCoord = '"' + $coordRoot.Replace('"', '`"') + '"'
$quotedBridge = '"' + $bridgeRoot.Replace('"', '`"') + '"'
$taskArguments = "-NoLogo -NoProfile -NonInteractive -File $quotedLauncher -CoordRoot $quotedCoord -BridgeRoot $quotedBridge -IntervalSeconds $([Math]::Max(5, $IntervalSeconds))"
$plan = [ordered]@{
  task_name = $TaskName
  run_as = if ($RunAsSystem) { 'SYSTEM' } else { 'CURRENT_USER_AT_LOGON' }
  executable = $pwsh
  arguments = $taskArguments
  working_directory = $repoRoot
  touch_desktop = $false
  registration_requested = [bool]$Register
}

if (-not $Register) {
  $plan | ConvertTo-Json -Depth 4
  Write-Output 'Preview only. Add -Register to create or replace this task.'
  exit 0
}

$executionLimit = if ($ExecutionTimeLimitHours -gt 0) { New-TimeSpan -Hours $ExecutionTimeLimitHours } else { [TimeSpan]::Zero }
$executionLimitXml = if ($ExecutionTimeLimitHours -gt 0) { "PT$($ExecutionTimeLimitHours)H" } else { 'PT0S' }
$scheduledTasks = Get-Command Register-ScheduledTask -ErrorAction SilentlyContinue
if ($scheduledTasks) {
  $action = New-ScheduledTaskAction -Execute $pwsh -Argument $taskArguments -WorkingDirectory $repoRoot
  $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit $executionLimit -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
  if ($RunAsSystem) {
    $trigger = New-ScheduledTaskTrigger -AtStartup
    $principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
  } else {
    $trigger = New-ScheduledTaskTrigger -AtLogOn
    $principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
  }
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'AEP Core Host: durable coordination only; never desktop automation' -Force | Out-Null
} else {
  # PowerShell 7 installations frequently do not expose ScheduledTasks.  The
  # native schtasks client is present on supported Windows versions and avoids
  # silently falling back to Windows PowerShell just to register one task.
  # schtasks.exe has no command-line switch for ExecutionTimeLimit or
  # RestartOnFailure, so register from a generated task XML to give this fallback
  # the SAME real recovery semantics as the module branch.  <RunLevel> is the
  # XML equivalent of /RL LIMITED (or /RL HIGHEST under -RunAsSystem).
  # schtasks /TR limit (261 chars) is why the original launcher used a short
  # .cmd; XML registration avoids /TR entirely, so the same bound no longer
  # applies to <Arguments>. Keep this marker for the launcher-length guard: the
  # .cmd must still exist and stay short for direct/manual invocation.
  function Escape-AepXml([string]$value) {
    $value.Replace('&','&amp;').Replace('<','&lt;').Replace('>','&gt;').Replace('"','&quot;')
  }
  $run = '-CoordRoot ' + $quotedCoord + ' -BridgeRoot ' + $quotedBridge + ' -IntervalSeconds ' + [Math]::Max(5, $IntervalSeconds)
  $cmd = Escape-AepXml $taskLauncher
  $arguments = Escape-AepXml $run
  $workDir = Escape-AepXml $repoRoot
  if ($RunAsSystem) {
    $triggerXml = '<BootTrigger><Enabled>true</Enabled></BootTrigger>'
    $principalXml = '<UserId>SYSTEM</UserId><LogonType>ServiceAccount</LogonType><RunLevel>HighestAvailable</RunLevel>'
    # Always-on semantics: a transient battery-only window must not stop the
    # durable control plane. Matching the supervisor's recovery posture.
    $batteryXml = '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>'
  } else {
    $triggerXml = '<LogonTrigger><Enabled>true</Enabled></LogonTrigger>'
    $principalXml = '<UserId>' + (Escape-AepXml "$env:USERDOMAIN\$env:USERNAME") + '</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel>'
    $batteryXml = '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries><StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>'
  }
  $taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>AEP Core Host: durable coordination only; never desktop automation</Description></RegistrationInfo>
  <Triggers>$triggerXml</Triggers>
  <Principals><Principal id="Author">$principalXml</Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    $batteryXml
    <ExecutionTimeLimit>$executionLimitXml</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$cmd</Command>
      <Arguments>$arguments</Arguments>
      <WorkingDirectory>$workDir</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
  $xmlPath = Join-Path $env:TEMP ("aep-corehost-{0}.xml" -f [guid]::NewGuid().ToString('N'))
  try {
    [IO.File]::WriteAllText($xmlPath, $taskXml, [Text.UnicodeEncoding]::new($false, $true))
    & schtasks.exe /Create /TN $TaskName /XML $xmlPath /F
    if ($LASTEXITCODE -ne 0) { throw "schtasks registration failed with exit code $LASTEXITCODE" }
  } finally {
    Remove-Item -LiteralPath $xmlPath -Force -ErrorAction SilentlyContinue
  }
}
if ($Start) {
  & schtasks.exe /Run /TN $TaskName
  if ($LASTEXITCODE -ne 0) { throw "schtasks start failed with exit code $LASTEXITCODE" }
}
Write-Output "Registered $TaskName. Verify with: Get-ScheduledTask -TaskName '$TaskName' and inspect $coordRoot\runtime\aep-core-host.heartbeat.json"
