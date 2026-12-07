#Requires -Version 7.0
# Register the resident elevated executor -- ONCE.
#
# This is the P0 fix for "no elevation means no dispatch": instead of a UAC click
# per order, the machine keeps one elevated process that consumes the same order
# ledger the coordinator already writes.  The click moves from every dispatch to
# one install, and after that an unattended night is actually unattended.
#
# Why a scheduled task and not a Windows service: UI Automation only reaches
# windows in the interactive session.  A service lives in session 0, so it would
# be elevated and blind.  RunLevel Highest + LogonType Interactive is the only
# combination that gives a full token *and* the user's desktop.
#
# Refuses to run unless it is already elevated, because creating a Highest task
# from a normal token is denied and pretending otherwise hides the real blocker.
[CmdletBinding()]
param(
    [string]$TaskName = 'AEP-Elevated-Executor',
    [string]$CoordRoot = '',
    [double]$IntervalSeconds = 30,
    [switch]$Start,
    [switch]$Unregister
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $CoordRoot) { $CoordRoot = Join-Path $repo 'coordination' }
$CoordRoot = [IO.Path]::GetFullPath($CoordRoot)

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$elevated = [Security.Principal.WindowsPrincipal]::new($id).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $elevated) {
    [ordered]@{ status = 'REFUSED'; reason = 'NOT_ELEVATED'; changed = $false
        note = 'Creating a RunLevel Highest task from a normal token is denied; run this from an elevated shell.' } |
        ConvertTo-Json
    exit 2
}

if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        @{ status = 'ABSENT'; task = $TaskName; changed = $false } | ConvertTo-Json
        return
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    @{ status = 'UNREGISTERED'; task = $TaskName; changed = $true } | ConvertTo-Json
    return
}

# The executor must run on the repository's own interpreter, headless.  A
# python.exe here would put an empty console on the logon screen; a host
# interpreter would break the clone-and-reproduce promise.
$candidates = @()
$portableRoot = Join-Path $repo '.tools\portable-python'
if (Test-Path -LiteralPath $portableRoot -PathType Container) {
    $candidates += @(Get-ChildItem -LiteralPath $portableRoot -Filter 'pythonw.exe' -Recurse -Depth 1 -ErrorAction SilentlyContinue |
        Where-Object { $_.DirectoryName -match 'python-[0-9.]+-win-amd64$' } |
        Sort-Object FullName -Descending | ForEach-Object FullName)
}
$candidates += @(Join-Path $repo '.tools\agent-runtime\Scripts\pythonw.exe')
$interpreter = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $interpreter) {
    @{ status = 'REFUSED'; reason = 'NO_HEADLESS_INTERPRETER'; candidates = $candidates; changed = $false } |
        ConvertTo-Json
    exit 2
}
if (-not $interpreter.StartsWith($repo, [StringComparison]::OrdinalIgnoreCase)) {
    @{ status = 'REFUSED'; reason = 'RUNTIME_OUTSIDE_REPO'; interpreter = $interpreter; changed = $false } |
        ConvertTo-Json
    exit 2
}

$script = Join-Path $repo 'scripts\aep-elevated-executor.py'
if (-not (Test-Path -LiteralPath $script -PathType Leaf)) {
    @{ status = 'REFUSED'; reason = 'EXECUTOR_SCRIPT_MISSING'; script = $script; changed = $false } |
        ConvertTo-Json
    exit 2
}
# Fail closed: no declared targets means the loop would idle forever while
# looking healthy.  Say so at install time instead of at 03:00.  Two locations,
# operator first, mirroring the executor: coordination/ is gitignored so the
# shipped default has to live under runtime/ or a clone is permanently inert.
$declared = @()
foreach ($candidate in @((Join-Path $CoordRoot 'elevated_targets.json'),
                         (Join-Path $repo 'runtime\elevated_targets.json'))) {
    if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
    try { $declared = @((Get-Content -LiteralPath $candidate -Raw -Encoding utf8 | ConvertFrom-Json).targets) }
    catch { $declared = @() }
    break
}

$arguments = @(
    '-I', '-B', ('"{0}"' -f $script),
    '--coord-root', ('"{0}"' -f $CoordRoot),
    '--repo', ('"{0}"' -f $repo),
    '--python', ('"{0}"' -f (Join-Path (Split-Path -Parent $interpreter) 'python.exe')),
    '--interval-seconds', $IntervalSeconds
) -join ' '

$action = New-ScheduledTaskAction -Execute $interpreter -Argument $arguments -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive -RunLevel Highest
# ExecutionTimeLimit zero: a resident host that the scheduler cuts off is the
# 2026-12-06 failure again.  RestartCount covers a crash without a human.
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -Hidden
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal `
    -Settings $settings -Description 'AEP resident elevated executor; consumes the order ledger so unattended dispatch needs no UAC' `
    -Force | Out-Null

$started = $false
if ($Start) {
    Start-ScheduledTask -TaskName $TaskName
    Start-Sleep -Seconds 2
    $started = (Get-ScheduledTask -TaskName $TaskName).State -eq 'Running'
}

[ordered]@{
    status = 'REGISTERED'
    task = $TaskName
    interpreter = $interpreter
    coord_root = $CoordRoot
    interval_seconds = $IntervalSeconds
    declared_targets = $declared
    run_level = 'Highest'
    logon_type = 'Interactive'
    trigger = 'AtLogOn'
    execution_time_limit = 'PT0S'
    started = $started
    changed = $true
} | ConvertTo-Json -Depth 4
