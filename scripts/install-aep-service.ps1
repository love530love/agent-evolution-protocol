#Requires -Version 7.0
<#!
.SYNOPSIS
Elevated installer for the always-on AEP Core Host service.

.DESCRIPTION
Invoked by install-aep-service.cmd through a UAC elevation. Registers
AEP-CoreHost as a SYSTEM, boot-triggered, self-healing scheduled task with no
execution time limit. Core Host is coordination-only and never touches the
desktop, so SYSTEM is safe here. A JSON receipt is written to the workspace so
success/failure is verifiable without trusting a console message.

The same installation also registers AEP-Tray for the installing user's logon
and requests one immediate tray launch.  The tray is intentionally a separate
interactive-user task: Session 0 Core Host must never own the desktop UI.

This script DOES request elevation when launched by the .cmd. The agent
assistant cannot self-elevate on this host; a human must accept the UAC prompt.
#>
param(
  [string]$TaskName = 'AEP-CoreHost',
  [string]$TrayTaskName = 'AEP-Tray',
  [string]$TrayUser = '',
  [int]$IntervalSeconds = 30
)

# Non-ASCII parameters/messages never survive the console code page.
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$coordRoot = Join-Path $repoRoot 'coordination'
$receipt = Join-Path $coordRoot 'runtime' 'aep-service-install.receipt.json'

function Write-Receipt($body) {
  $body.schema = 'aep-service-install-receipt-v1'
  $body.at = [DateTime]::UtcNow.ToString('o')
  $body | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $receipt -Encoding utf8
}

function Get-AepTaskEvidence([string]$Name) {
  # The ScheduledTasks module is frequently absent from PowerShell 7.  Use it
  # when it exists, but retain a native, read-only fallback so registration is
  # not misreported as failure merely because the module cannot be imported.
  $command = Get-Command Get-ScheduledTask -ErrorAction SilentlyContinue
  if ($command) {
    $task = Get-ScheduledTask -TaskName $Name -ErrorAction Stop
    $info = Get-ScheduledTaskInfo -TaskName $Name
    return [ordered]@{
      query_backend = 'ScheduledTasks'
      task_state = [string]$task.State
      run_as = [string]$task.Principal.UserId
      logon_type = [string]$task.Principal.LogonType
      trigger = (@($task.Triggers | ForEach-Object { $_.CimClass.CimClassName })) -join ','
      last_run = [string]$info.LastRunTime
      last_result = $info.LastTaskResult
    }
  }

  & schtasks.exe /Query /TN $Name 2>$null | Out-Null
  if ($LASTEXITCODE -ne 0) {
    throw "schtasks query failed for $Name with exit code $LASTEXITCODE"
  }
  return [ordered]@{
    query_backend = 'schtasks.exe'
    task_state = 'TASK_REGISTERED_UNVERIFIED'
    run_as = 'UNVERIFIED_BY_SCHTASKS'
    logon_type = 'UNVERIFIED_BY_SCHTASKS'
    trigger = 'UNVERIFIED_BY_SCHTASKS'
    last_run = 'UNVERIFIED_BY_SCHTASKS'
    last_result = 'UNVERIFIED_BY_SCHTASKS'
  }
}

function Resolve-TrayUser {
  if (-not [string]::IsNullOrWhiteSpace($TrayUser)) {
    return $TrayUser
  }
  if ([string]::IsNullOrWhiteSpace($env:USERNAME)) {
    throw 'Cannot determine the interactive user for AEP-Tray. Pass -TrayUser explicitly.'
  }
  if ([string]::IsNullOrWhiteSpace($env:USERDOMAIN)) {
    return $env:USERNAME
  }
  return "$($env:USERDOMAIN)\$($env:USERNAME)"
}

function Register-AepTrayTask([string]$Name, [string]$RunAsUser, [string]$Launcher) {
  if (-not (Test-Path -LiteralPath $Launcher -PathType Leaf)) {
    throw "Tray launcher missing: $Launcher"
  }
  # /IT keeps the tray in the named user's interactive session.  It is a
  # dashboard, never a replacement for the SYSTEM Core Host or desktop relay.
  $taskCommand = "wscript.exe `"$Launcher`""
  & schtasks.exe /Create /TN $Name /TR $taskCommand /SC ONLOGON /RU $RunAsUser /RL LIMITED /IT /F | Out-Null
  if ($LASTEXITCODE -ne 0) {
    throw "schtasks create failed for $Name with exit code $LASTEXITCODE"
  }
  & schtasks.exe /Run /TN $Name | Out-Null
  if ($LASTEXITCODE -ne 0) {
    throw "schtasks run failed for $Name with exit code $LASTEXITCODE"
  }
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin) {
  # Never overwrite a prior successful/reviewable receipt merely because a
  # later non-elevated attempt was refused.  On a fresh workspace, writing a
  # refusal receipt remains useful diagnostic evidence.
  if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) {
    Write-Receipt ([ordered]@{ status = 'NOT_ELEVATED'; user = $identity.Name; detail = 'UAC was not granted; nothing installed.' })
  }
  [Console]::Error.WriteLine('NOT_ELEVATED: this installer must run from an elevated (administrator) process.')
  exit 2
}

$result = [ordered]@{
  status = 'STARTED'
  user = $identity.Name
  task_name = $TaskName
  tray_task_name = $TrayTaskName
  repo_root = $repoRoot
}
try {
  $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($repoRoot))
  if ($drive.DriveType -ne [IO.DriveType]::Fixed) {
    throw "Repository is not on a fixed drive ($($drive.DriveType)); SYSTEM may not see it."
  }
  $runtime = Join-Path $repoRoot '.tools' 'agent-runtime' 'Scripts' 'python.exe'
  if (-not (Test-Path -LiteralPath $runtime -PathType Leaf)) {
    throw "Project runtime missing: $runtime"
  }

  & (Join-Path $PSScriptRoot 'register-core-host-task.ps1') `
      -TaskName $TaskName -IntervalSeconds $IntervalSeconds `
      -CoordRoot $coordRoot -BridgeRoot $coordRoot `
      -RunAsSystem -Register -Start -ExecutionTimeLimitHours 0
  if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) {
    throw "register-core-host-task.ps1 exited with $LASTEXITCODE"
  }

  $trayLauncher = Join-Path $repoRoot 'start-aep-tray.vbs'
  $trayRunAsUser = Resolve-TrayUser
  Register-AepTrayTask -Name $TrayTaskName -RunAsUser $trayRunAsUser -Launcher $trayLauncher

  $taskEvidence = Get-AepTaskEvidence $TaskName
  $trayTaskEvidence = Get-AepTaskEvidence $TrayTaskName
  # Registration/start request is not a durable-process or delivery proof.
  # A subsequent resident-status check must observe a fresh identity-bound heartbeat
  # before any caller may claim CORE_RUNNING.
  $result.status = 'TASK_REGISTERED'
  foreach ($name in $taskEvidence.Keys) { $result[$name] = $taskEvidence[$name] }
  $result.tray = [ordered]@{
    task_name = $TrayTaskName
    run_as = $trayRunAsUser
    launcher = $trayLauncher
    launch_requested = $true
    task_evidence = $trayTaskEvidence
  }
  $result.heartbeat = "$coordRoot\runtime\aep-core-host.heartbeat.json"
  Write-Receipt $result
  Write-Output "TASK_REGISTERED $TaskName (SYSTEM) and $TrayTaskName (interactive logon). Verify a fresh Core heartbeat and tray mutex before treating either as live. Receipt: $receipt"
  exit 0
} catch {
  $result.status = 'FAILED'
  $result.detail = $_.Exception.Message
  Write-Receipt $result
  [Console]::Error.WriteLine("INSTALL_FAILED: $($_.Exception.Message)")
  exit 1
}
