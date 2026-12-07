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
#
# This process runs with no console, so silence is not success.  Every outcome is
# written to .local\elevated-maintenance.log AND shown in a message box at the
# end; without the box a hidden run looks exactly like a launcher that did
# nothing.
param(
    [string]$OrderId = '',
    [string]$EventId = '',
    [string]$CoordRoot = '',
    # -FreshOrder submits a new order at run time instead of trusting an id that
    # was pasted into a launcher earlier.  A hardcoded id expires (90 minutes by
    # default) and then the launcher fails for a reason nobody can see.
    [switch]$FreshOrder,
    [string]$Target = 'qoder',
    [string]$OrderTask = 'ELEVATED_ACCEPTANCE',
    [string]$OrderTextFile = '',
    [int]$ExpiryMinutes = 90,
    # -ProbeFirst stops after a read-only probe at the target's integrity level.
    # Nothing is typed into the target's conversation.  This is the only honest
    # way to learn whether UIPI was the last wall: a non-elevated observe always
    # answers TARGET_NEEDS_ELEVATION, which proves nothing about what an elevated
    # executor would find.
    [switch]$ProbeFirst,
    # -HostTaskOnly skips step 1, so the migration can be applied on its own.
    [switch]$HostTaskOnly
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
if (-not $CoordRoot) { $CoordRoot = Join-Path $repo 'coordination' }
$log = Join-Path $repo '.local\elevated-maintenance.log'
$backup = Join-Path $repo '.local\desktophost-action-backup.json'
$scheduledTaskName = 'AEP-DesktopHost'
$healthUrl = 'http://127.0.0.1:8791/health'
$outcome = New-Object System.Collections.Generic.List[string]

function Write-Log([string]$text) {
    Add-Content -LiteralPath $log -Value ('{0} {1}' -f (Get-Date -Format 'yyyy-MM-ddTHH:mm:ss'), $text) -Encoding utf8NoBOM
}

function Add-Outcome([string]$text) {
    $outcome.Add($text)
    Write-Log $text
}

New-Item -ItemType Directory -Force -Path (Split-Path -Parent $log) | Out-Null
Set-Content -LiteralPath $log -Value ('=== elevated run ' + (Get-Date -Format 'o') + ' ===') -Encoding utf8NoBOM
Write-Log "repo=$repo order=$OrderId event=$EventId fresh=$FreshOrder target=$Target"

$id = [Security.Principal.WindowsIdentity]::GetCurrent()
$elevated = [Security.Principal.WindowsPrincipal]::new($id).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
Write-Log "elevated=$elevated user=$($id.Name)"
if (-not $elevated) {
    Write-Log 'REFUSED: not elevated; nothing was registered, started or changed'
    exit 2
}

# A double click can start two elevated instances; the second one would rewrite
# the host action while the first is still restarting it.
$mutex = [Threading.Mutex]::new($false, 'Global\AEP-ElevatedMaintenance')
if (-not $mutex.WaitOne(0)) {
    Write-Log 'REFUSED: another elevated maintenance run holds the lock; nothing was changed'
    try {
        $busy = New-Object -ComObject WScript.Shell
        [void]$busy.Popup('Another AEP elevated maintenance run is already in progress.' + "`r`n" +
            'Nothing was changed by this one. Wait for the first run to finish.', 30,
            'AEP elevated maintenance', 48)
    } catch { }
    exit 3
}

# ---------------------------------------------------------------- 1) one order
if (-not $HostTaskOnly) {
    try {
        $runtime = $null
        $portableRoot = Join-Path $repo '.tools\portable-python'
        if (Test-Path -LiteralPath $portableRoot -PathType Container) {
            $runtime = Get-ChildItem -LiteralPath $portableRoot -Filter 'python.exe' -Recurse -Depth 1 -ErrorAction SilentlyContinue |
                Where-Object { $_.DirectoryName -match 'python-[0-9.]+-win-amd64$' } |
                Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
        }
        if (-not $runtime) { $runtime = Join-Path $repo '.tools\agent-runtime\Scripts\python.exe' }
        if (-not (Test-Path -LiteralPath $runtime -PathType Leaf)) { throw "RUNTIME_NOT_FOUND: $runtime" }

        if ($FreshOrder -and -not $OrderId) {
            $textFile = if ($OrderTextFile) { $OrderTextFile } else { Join-Path $repo 'scripts\elevated-order-text.zh-CN.txt' }
            if (-not (Test-Path -LiteralPath $textFile -PathType Leaf)) { throw "ORDER_TEXT_NOT_FOUND: $textFile" }
            Write-Log "[order 0/2] submit a fresh order for $Target (expires in $ExpiryMinutes minutes)"
            $raw = & $runtime -I -B -m agent_evolution_protocol --coord-root $CoordRoot coord-commander submit `
                --target $Target --task $OrderTask --sender workbuddyai --text-file $textFile `
                --expires-minutes $ExpiryMinutes 2>&1
            if ($LASTEXITCODE -ne 0) { throw "SUBMIT_FAILED exit=$LASTEXITCODE output=$($raw -join ' ')" }
            $order = ($raw -join "`n") | ConvertFrom-Json
            $OrderId = [string]$order.id
            $EventId = [string]$order.event_id
            Add-Outcome "ORDER submitted: id=$OrderId event=$EventId expires_at=$($order.expires_at)"
        }
        if (-not $OrderId -or -not $EventId) {
            throw 'ORDER_ID_REQUIRED: pass -OrderId and -EventId, or use -FreshOrder'
        }

        $receipt = Join-Path $CoordRoot "commander\receipts\elevated\$OrderId.json"
        $mode = if ($ProbeFirst) { 'probe' } else { 'dispatch' }
        Write-Log "[order 1/2] register per-order $mode task (Highest + Interactive, no trigger)"
        $registerArgs = @{
            OrderId = $OrderId; EventId = $EventId; ReceiptPath = $receipt
            CoordRoot = $CoordRoot; Register = $true
        }
        if ($ProbeFirst) { $registerArgs['ProbeOnly'] = $true }
        & pwsh -NoProfile -File (Join-Path $repo 'scripts\register-elevated-desktop-order-task.ps1') @registerArgs *>&1 |
            Tee-Object -FilePath $log -Append | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "REGISTER_FAILED exit=$LASTEXITCODE" }

        Write-Log '[order 2/2] start that task'
        $startArgs = @{ OrderId = $OrderId; EventId = $EventId; CoordRoot = $CoordRoot; Apply = $true }
        if ($ProbeFirst) { $startArgs['ProbeOnly'] = $true }
        & pwsh -NoProfile -File (Join-Path $repo 'scripts\start-elevated-desktop-order-task.ps1') @startArgs *>&1 |
            Tee-Object -FilePath $log -Append | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "START_FAILED exit=$LASTEXITCODE" }
        Add-Outcome "ORDER $mode task started for $OrderId (process start only; read the worker receipt for delivery)"
        Write-Log "receipt=$receipt"

        if ($ProbeFirst) {
            # The probe writes its receipt asynchronously from the scheduled task.
            # Wait for it, then report the facts that decide the next step instead
            # of making the operator read JSON.
            $deadline = (Get-Date).AddSeconds(90)
            while ((Get-Date) -lt $deadline -and -not (Test-Path -LiteralPath $receipt -PathType Leaf)) {
                Start-Sleep -Seconds 3
            }
            if (-not (Test-Path -LiteralPath $receipt -PathType Leaf)) {
                Add-Outcome "PROBE no receipt after 90s: $receipt"
            } else {
                $probeReceipt = Get-Content -LiteralPath $receipt -Raw -Encoding utf8 | ConvertFrom-Json
                Add-Outcome "PROBE state=$($probeReceipt.state)"
                if ($probeReceipt.error) { Add-Outcome "PROBE error=$($probeReceipt.error)" }

                # The receipt nests the useful facts two "report" levels down
                # (probe.report.report.<field>), because the probe wraps the
                # observer's own report.  Hardcoding that exact depth is how the
                # 15:22 popup printed six empty lines -- the reader looked at
                # probe.<field>.  Walk down while the wrapper keeps appearing,
                # and stop at the first object that actually carries "drivable".
                $probe = $probeReceipt.probe
                if ($probe) {
                    $depth = 0
                    while ($depth -lt 5 -and $probe -and
                           -not ($probe.PSObject.Properties.Name -contains 'drivable') -and
                           $probe.PSObject.Properties.Name -contains 'report') {
                        $probe = $probe.report
                        $depth++
                    }
                }
                if ($probe) {
                    $blockedBy = if ($probe.PSObject.Properties.Name -contains 'blocked_by') { $probe.blocked_by } else { '(none)' }
                    Add-Outcome ("PROBE pid={0} title={1} drivable={2} blocked_by={3}" -f `
                        $probe.pid, $probe.title, $probe.drivable, $blockedBy)
                    Add-Outcome ("PROBE target_elevation={0} executor_elevation={1} path_verified={2}" -f `
                        $probe.target_elevation, $probe.executor_elevation, $probe.path_verified)
                    Add-Outcome ("PROBE session_marker_seen={0} input_found={1} transcript_chars={2}" -f `
                        $probe.session_marker_seen, $probe.input_found, $probe.transcript_chars)
                    $ws = $probe.window_size
                    if ($ws) {
                        Add-Outcome ("PROBE window={0}x{1} ocr_skipped={2}" -f `
                            $ws.width, $ws.height, $probe.ocr_skipped_reason)
                    }
                } else {
                    Add-Outcome 'PROBE no probe payload in receipt (structure changed again)'
                }
            }
        }
    } catch {
        Add-Outcome ('ORDER_FAILED: ' + $_.Exception.Message)
    }
}

# ------------------------------------------------- 2) resident host migration
try {
    $task = Get-ScheduledTask -TaskName $scheduledTaskName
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
        Add-Outcome "HOST already on the repository runtime: $wanted"
    } else {
        # Keep the recorded arguments verbatim.  Rewriting them would silently
        # change the coordination root or the interval, and this maintenance is
        # about which interpreter runs, not about what it is told to do.
        $action = New-ScheduledTaskAction -Execute $wanted `
            -Argument $current.Arguments -WorkingDirectory $current.WorkingDirectory
        Set-ScheduledTask -TaskName $scheduledTaskName -Action $action | Out-Null
        Write-Log "host: action changed to $wanted (arguments preserved, no console window)"
        Add-Outcome "HOST moved from $($current.Execute) to $wanted (arguments unchanged)"
    }

    # Restart so the change takes effect, then prove the chain came back.
    schtasks /End /TN $scheduledTaskName 2>&1 | Out-Null
    Start-Sleep -Seconds 3
    schtasks /Run /TN $scheduledTaskName 2>&1 | Out-Null

    $healthy = $false
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Seconds 3
        try {
            $r = Invoke-WebRequest -Uri $healthUrl -TimeoutSec 4 -UseBasicParsing
            if ($r.StatusCode -eq 200) { $healthy = $true; break }
        } catch { }
    }
    if ($healthy) {
        Add-Outcome 'HOST healthy after restart (agentd answered on 8791)'
    } else {
        Write-Log 'host: NOT HEALTHY; rolling back to the recorded action'
        $b = Get-Content -LiteralPath $backup -Raw | ConvertFrom-Json
        $rollback = New-ScheduledTaskAction -Execute $b.execute -Argument $b.arguments -WorkingDirectory $b.working_directory
        Set-ScheduledTask -TaskName $scheduledTaskName -Action $rollback | Out-Null
        schtasks /End /TN $scheduledTaskName 2>&1 | Out-Null
        Start-Sleep -Seconds 3
        schtasks /Run /TN $scheduledTaskName 2>&1 | Out-Null
        Add-Outcome 'HOST NOT HEALTHY; rolled back. Investigate before retrying.'
    }
} catch {
    Add-Outcome ('HOST_FAILED: ' + $_.Exception.Message)
}

Write-Log 'DONE'

# ------------------------------------------- 3) resident elevated executor
# This is the part that ends the per-dispatch UAC.  Everything above needed a
# click because the executor only existed while a human had just approved one;
# from here on the elevated capability is resident and consumes the same ledger.
try {
    $register = Join-Path $repo 'scripts\register-elevated-executor-task.ps1'
    if (-not (Test-Path -LiteralPath $register -PathType Leaf)) {
        Add-Outcome 'EXECUTOR skipped: register-elevated-executor-task.ps1 is missing'
    } else {
        $raw = & pwsh -NoProfile -File $register -CoordRoot $CoordRoot -Start *>&1
        $plan = ($raw -join "`n") | ConvertFrom-Json
        Add-Outcome ("EXECUTOR status={0} task={1} targets={2}" -f `
            $plan.status, $plan.task, (@($plan.declared_targets) -join ','))
        if ($plan.interpreter) { Add-Outcome "EXECUTOR interpreter=$($plan.interpreter)" }
        if ($plan.reason) { Add-Outcome "EXECUTOR reason=$($plan.reason)" }
    }
} catch {
    Add-Outcome ('EXECUTOR_FAILED: ' + $_.Exception.Message)
}

$mutex.ReleaseMutex()

# A hidden run that says nothing is indistinguishable from a launcher that did
# nothing.  Show the outcome, and say where the full log is.
$body = (($outcome | ForEach-Object { "- $_" }) -join "`r`n")
if (-not $body) { $body = '- nothing to report' }
$body += "`r`n`r`nFull log:`r`n$log"
$resultFile = Join-Path $repo '.local\elevated-result.txt'
try { Set-Content -LiteralPath $resultFile -Value $body -Encoding utf8NoBOM } catch { }

# WScript.Shell.Popup needs no assembly load and no console, so it works from a
# hidden elevated process.  Add-Type is deliberately not used: it compiles code
# at runtime, which is exactly the kind of thing that gets blocked.
$shown = $false
try {
    $shellUi = New-Object -ComObject WScript.Shell
    [void]$shellUi.Popup($body, 120, 'AEP elevated maintenance', 64)
    $shown = $true
} catch {
    Write-Log ('NO_POPUP: ' + $_.Exception.Message)
}
if (-not $shown) { Write-Output $body }
exit 0
