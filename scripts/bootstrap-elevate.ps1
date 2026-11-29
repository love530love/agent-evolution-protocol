#Requires -Version 7.0
<#!
.SYNOPSIS
Self-elevating bootstrap. Launched non-elevated by install-aep-service.cmd;
requests UAC and then runs install-aep-service.ps1 in the elevated process.
#>
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

$installer = Join-Path $PSScriptRoot 'install-aep-service.ps1'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

if ($isAdmin) {
  & $installer
  exit $LASTEXITCODE
}

# Re-launch THIS bootstrap elevated, pointing at the installer.
$quoted = '"' + $installer.Replace('"', '`"') + '"'
$args = @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', $quoted)
# Use the exact pwsh that is already running this script (7.x), never a PATH
# re-lookup that could resolve Windows PowerShell 5.1 after elevation.
$pwsh = (Get-Process -Id $PID).Path
try {
  $proc = Start-Process -FilePath $pwsh -ArgumentList $args -Verb RunAs -Wait -PassThru
  exit $proc.ExitCode
} catch {
  [Console]::Error.WriteLine("UAC_ELEVATION_FAILED: $($_.Exception.Message)")
  exit 2
}
