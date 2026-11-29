#Requires -Version 7.0
<#!
.SYNOPSIS
Removes the always-on AEP Core Host service and writes a JSON receipt.
Invoked elevated by the tray controller or directly by an administrator.
#>
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$coordRoot = Join-Path $repoRoot 'coordination'
$receipt = Join-Path $coordRoot 'runtime' 'aep-service-install.receipt.json'
$taskName = 'AEP-CoreHost'
$trayTaskName = 'AEP-Tray'

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  # Do NOT touch the receipt here: an accidental non-elevated launch must not
  # overwrite a genuine INSTALLED/UNINSTALLED record with NOT_ELEVATED.
  [Console]::Error.WriteLine('NOT_ELEVATED: uninstall requires administrator.')
  exit 2
}

$result = [ordered]@{ status = 'UNINSTALL_STARTED'; task_name = $taskName; user = $identity.Name }
try {
  foreach ($name in @($taskName, $trayTaskName)) {
    & schtasks.exe /Query /TN $name 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
      & schtasks.exe /End /TN $name 2>$null | Out-Null
      & schtasks.exe /Delete /TN $name /F 2>$null | Out-Null
      if ($LASTEXITCODE -ne 0) {
        throw "schtasks delete failed for $name with exit code $LASTEXITCODE"
      }
    }
  }
  & schtasks.exe /Query /TN $taskName 2>$null | Out-Null
  $coreGone = $LASTEXITCODE -ne 0
  & schtasks.exe /Query /TN $trayTaskName 2>$null | Out-Null
  $trayGone = $LASTEXITCODE -ne 0
  $gone = $coreGone -and $trayGone
  $result.status = if ($gone) { 'UNINSTALLED' } else { 'UNINSTALL_INCOMPLETE' }
  $result.task_gone = $gone
  $result.tray_task_name = $trayTaskName
  $result.tray_task_gone = $trayGone
} catch {
  $result.status = 'FAILED'
  $result.detail = $_.Exception.Message
}
$result.schema = 'aep-service-install-receipt-v1'
$result.at = [DateTime]::UtcNow.ToString('o')
$result | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $receipt -Encoding utf8

if ($result.status -eq 'UNINSTALLED') {
  Write-Output "UNINSTALLED $taskName. Receipt: $receipt"
  exit 0
}
[Console]::Error.WriteLine("UNINSTALL_FAILED: $($result.detail)")
exit 1
