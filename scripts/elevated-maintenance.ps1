#Requires -Version 7.0
# One-shot elevated maintenance, ASCII only (cmd.exe reads scripts in the OEM
# code page, so non-ASCII here turns into garbled tokens).
#
#   1) dispatch exactly one DEPOSITED order from a highest-integrity token
#   2) move the resident host task onto the repository's own runtime and off the
#      console window: the portable runtime's pythonw.exe instead of the
#      machine-wide interpreter that built the venv
#
# The two steps are independent: one failing does not block the other.
# Nothing is registered, started or changed unless this process is elevated.
param(
    [string]$OrderId = '',
    [string]$EventId = '',
    [string]$CoordRoot = '',
    # -HostTaskOnly skips step 1, so the migration can be applied on its own.
    [switch]$HostTaskOnly
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $CoordRoot) { $CoordRoot = Join-Path $repo 'coordination' }
$log = Join-Path $repo '.local\elevated-maintenance.log'
$backup = Join-Path $repo '.local\desktophost-action-backup.json'
$taskName = 'AEP-DesktopHost'
$healthUrl = 'http://127.0.0.1:8791/health'

function Write-Log([string]$text) {
    Add-Content -LiteralPath $log -Value ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'), $text) -Encoding utf8NoBOM
}

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null
Set-Content -LiteralPath $log -Value ('=== elevated run ' + (Get-Date -Format 'o') + ' ===') -Encoding utf8NoBOM
Write-Log "repo=$repo order=$OrderId event=$EventId"

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$elevated = [Security.Principal.WindowsPrincipal]::new($id).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Log "elevated=$elevated user=$($id.Name)"
if (-not $elevated) {
    Write-Log 'REFUSED: not elevated; nothing was registered, started or changed'
    exit 2
}

# ---------------------------------------------------------------- 1) one order
if (-not $HostTaskOnly) {
    if (-not $OrderId -or -not $EventId) {
        Write-Log 'REFUSED: -OrderId and -EventId are both required unless -HostTaskOnly is used'
        exit 2
    }
    $receipt = Join-Path $CoordRoot "commander\receipts\elevated\$OrderId.json"
    try {
        Write-Log '[order 1/2] register per-order task (Highest + Interactive, no trigger)'
        & pwsh -NoProfile -File (Join-Path $repo 'scripts\register-elevated-desktop-order-task.ps1') `
            -OrderId $OrderId -EventId $EventId -ReceiptPath $receipt -CoordRoot $CoordRoot -Register *>&1 |
            Tee-Object -FilePath $log -Append | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "REGISTER_FAILED exit=$LASTEXITCODE" }

        Write-Log '[order 2/2] start that task'
        & pwsh -NoProfile -File (Join-Path $repo 'scripts\start-elevated-desktop-order-task.ps1') `
            -OrderId $OrderId -EventId $EventId -CoordRoot $CoordRoot -Apply *>&1 |
            Tee-Object -FilePath $log -Append | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "START_FAILED exit=$LASTEXITCODE" }
        Write-Log 'ORDER: task started. Process-start evidence only; read the worker receipt.'
    } catch {
        Write-Log ('ORDER_FAILED: ' + $_.Exception.Message)
    }
    Write-Log "receipt=$receipt"
}

# ------------------------------------------------- 2) resident host migration
try {
    $task = Get-ScheduledTask -TaskName $taskName
    $current = $task.Actions | Select-Object -First 1
    Write-Log "host: current execute=$($current.Execute)"
    @{
        execute = $current.Execute
        arguments = $current.Arguments
        working_directory = $current.WorkingDirectory
    } | ConvertTo-Json | Set-Content -LiteralPath $backup -Encoding utf8NoBOM
    Write-Log "host: backup written to $backup"

    # Prefer the portable runtime: its base install is inside the repository, so
    # a clone reproduces it, and it ships pythonw.exe so no console is created.
    # The venv is only a fallback, because its pyvenv.cfg `home` points at
    # whatever interpreter built it.
    $candidates = @()
    $portableRoot = Join-Path $repo '.tools\portable-python'
    if (Test-Path -LiteralPath $portableRoot -PathType Container) {
        $candidates += @(Get-ChildItem -LiteralPath $portableRoot -Filter 'pythonw.exe' -Recurse -Depth 1 -ErrorAction SilentlyContinue |
            Where-Object { $_.DirectoryName -match 'python-[0-9.]+-win-amd64$' } |
            Sort-Object FullName -Descending | ForEach-Object FullName)
    }
    $candidates += @(Join-Path $repo '.tools\agent-runtime\Scripts\pythonw.exe')
    $wanted = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
    if (-not $wanted) { throw "PYTHONW_NOT_FOUND: none of $($candidates -join ', ')" }
    if (-not $wanted.StartsWith($repo, [StringComparison]::OrdinalIgnoreCase)) {
        throw "RUNTIME_OUTSIDE_REPO: $wanted"
    }
    Write-Log "host: target interpreter=$wanted"

    if ([string]::Equals($current.Execute, $wanted, [System.StringComparison]::OrdinalIgnoreCase)) {
        Write-Log 'host: already on the repository runtime; no change'
    } else {
        # Keep the recorded arguments verbatim.  Rewriting them would silently
        # change the coordination root or the interval, and this maintenance is
        # about which interpreter runs, not about what it is told to do.
        $action = New-ScheduledTaskAction -Execute $wanted `
            -Argument $current.Arguments -WorkingDirectory $current.WorkingDirectory
        Set-ScheduledTask -TaskName $taskName -Action $action | Out-Null
        Write-Log "host: action changed to $wanted (arguments preserved, no console window)"
    }

    # Restart so the change takes effect, then prove the chain came back.
    schtasks /End /TN $taskName 2>&1 | Out-Null
    Start-Sleep -Seconds 3
    schtasks /Run /TN $taskName 2>&1 | Out-Null

    $healthy = $false
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Seconds 3
        try {
            $r = Invoke-WebRequest -Uri $healthUrl -TimeoutSec 4 -UseBasicParsing
            if ($r.StatusCode -eq 200) { $healthy = $true; break }
        } catch { }
    }
    if ($healthy) {
        Write-Log 'host: HEALTHY after restart (agentd answered on 8791)'
    } else {
        Write-Log 'host: NOT HEALTHY; rolling back to the recorded action'
        $b = Get-Content -LiteralPath $backup -Raw | ConvertFrom-Json
        $rollback = New-ScheduledTaskAction -Execute $b.execute -Argument $b.arguments -WorkingDirectory $b.working_directory
        Set-ScheduledTask -TaskName $taskName -Action $rollback | Out-Null
        schtasks /End /TN $taskName 2>&1 | Out-Null
        Start-Sleep -Seconds 3
        schtasks /Run /TN $taskName 2>&1 | Out-Null
        Write-Log 'host: rolled back; investigate before retrying'
    }
} catch {
    Write-Log ('HOST_FAILED: ' + $_.Exception.Message)
}

Write-Log 'DONE'
exit 0
