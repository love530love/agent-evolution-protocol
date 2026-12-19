#Requires -Version 7.0
<#
.SYNOPSIS
Reference wake adapter template backed by `aep coord-bridge-deliver`.

.DESCRIPTION
Copy this file to `<COORD>/wake_adapters/<agent>.ps1` (for example
`qoder.ps1`, `claude_code.ps1`, `cursor.ps1`, `codex.ps1`).  `coord-watch`
invokes it as:

    pwsh -NoProfile -ExecutionPolicy Bypass -File <adapter> -WakeFile <wake.json>

The adapter reads the wake request, calls the portable AEP runtime to run
`coord-bridge-deliver --apply` (windows_observer before/after probes, managed
safety gate, controlled clipboard + focus + Ctrl+V + Enter), and prints the
single-line structured JSON receipt on stdout so `coord-watch` can grade it
with `physical_delivery.build_receipt` (DELIVERY_VERIFIED / DISPATCHED /
FAILED).  No token or secret is handled here.

Parameters:
  -WakeFile      required; wake request JSON (id, to, deliver_text, task, ...)
  -Agent         override agent id (default: wake.to)
  -Marker        override marker (default: AEP-WAKE-<wake.id>)
  -Window        window title fragment to focus (default: wake.window)
  -ExpectedHwnd  expected target HWND (default: wake.expected_hwnd)
  -RepoRoot      repo containing aep.ps1 (default: env AEP_REPO_ROOT, then
                 searched upward from this script)
  -CoordRoot     coordination root (default: env AEP_COORD_ROOT, then the
                 parent of wake_adapters/, then <RepoRoot>/coordination)
  -DryRun        preview only (no clipboard write, focus, or key input)
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory = $true)][string]$WakeFile,
  [string]$Agent = '',
  [string]$Marker = '',
  [string]$Window = '',
  [int]$ExpectedHwnd = 0,
  [string]$RepoRoot = '',
  [string]$CoordRoot = '',
  [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Write-FailureReceipt([string]$Message, [string]$MarkerText, [string]$AgentId) {
  $payload = [ordered]@{
    schema = 'aep-desktop-bridge-v1'
    status = 'FAILED'
    agent = $AgentId
    action = 'type'
    dispatched = $false
    error = $Message
    before_probe = $null
    after_probe = $null
    marker = $MarkerText
    expected_hwnd = $(if ($ExpectedHwnd -gt 0) { $ExpectedHwnd } else { $null })
  }
  Write-Output ($payload | ConvertTo-Json -Compress -Depth 8)
  exit 1
}

function Find-RepoRoot([string]$Start) {
  $dir = $Start
  for ($i = 0; $i -lt 8 -and $dir; $i++) {
    if (Test-Path -LiteralPath (Join-Path $dir 'aep.ps1') -PathType Leaf) { return $dir }
    $parent = Split-Path -Parent $dir
    if (-not $parent -or $parent -eq $dir) { break }
    $dir = $parent
  }
  return ''
}

function Get-PortablePython([string]$Repo) {
  $specPath = Join-Path $Repo 'runtime' 'python-runtime.json'
  if (-not (Test-Path -LiteralPath $specPath -PathType Leaf)) { return '' }
  try {
    $spec = Get-Content -LiteralPath $specPath -Raw -Encoding utf8 | ConvertFrom-Json
    if ($spec.schema -ne 1 -or $spec.directory -notmatch '^python-[0-9.]+-win-amd64$') { return '' }
    $python = Join-Path $Repo ('.tools/portable-python/' + $spec.directory + '/python.exe')
    if (Test-Path -LiteralPath $python -PathType Leaf) { return $python }
  } catch { }
  return ''
}

$markerText = $Marker
$agentId = $Agent
try {
  if (-not (Test-Path -LiteralPath $WakeFile -PathType Leaf)) {
    Write-FailureReceipt "WAKE_FILE_MISSING" $markerText $agentId
  }
  $wake = Get-Content -LiteralPath $WakeFile -Raw -Encoding utf8 | ConvertFrom-Json
  if (-not $agentId) { $agentId = [string]$wake.to }
  $wakeId = [string]$wake.id
  $text = [string]$wake.deliver_text
  if (-not $text -and $wake.task) { $text = [string]$wake.task }
  if (-not $markerText) {
    if ($wakeId) { $markerText = "AEP-WAKE-$wakeId" } else { $markerText = $text.Trim() }
  }
  if (-not $agentId) { Write-FailureReceipt 'WAKE_MISSING_AGENT' $markerText $agentId }
  if (-not $text) { Write-FailureReceipt 'WAKE_MISSING_DELIVER_TEXT' $markerText $agentId }
  if (-not $Window) { $Window = [string]$wake.window }
  if ($ExpectedHwnd -le 0 -and $wake.expected_hwnd) {
    $parsed = 0
    if ([int]::TryParse([string]$wake.expected_hwnd, [ref]$parsed) -and $parsed -gt 0) { $ExpectedHwnd = $parsed }
  }

  $repo = $RepoRoot
  if (-not $repo) { $repo = [string]$env:AEP_REPO_ROOT }
  if (-not $repo) { $repo = Find-RepoRoot $PSScriptRoot }
  if (-not $repo -or -not (Test-Path -LiteralPath (Join-Path $repo 'aep.ps1') -PathType Leaf)) {
    Write-FailureReceipt 'AEP_REPO_ROOT_NOT_FOUND' $markerText $agentId
  }
  $coord = $CoordRoot
  if (-not $coord) { $coord = [string]$env:AEP_COORD_ROOT }
  if (-not $coord) {
    if ((Split-Path -Leaf $PSScriptRoot) -eq 'wake_adapters') {
      $coord = Split-Path -Parent $PSScriptRoot
    } else {
      $coord = Join-Path $repo 'coordination'
    }
  }
  $python = Get-PortablePython $repo
  if (-not $python) { Write-FailureReceipt 'PORTABLE_PYTHON_NOT_FOUND' $markerText $agentId }

  $argList = @(
    '-I', '-B', '-m', 'agent_evolution_protocol',
    '--coord-root', $coord,
    'coord-bridge-deliver',
    '--agent', $agentId,
    '--text', $text,
    '--marker', $markerText
  )
  if ($Window) { $argList += @('--window', $Window) }
  if ($ExpectedHwnd -gt 0) { $argList += @('--expected-hwnd', [string]$ExpectedHwnd) }
  if ($DryRun) { $argList += '--dry-run' } else { $argList += '--apply' }

  $psi = [System.Diagnostics.ProcessStartInfo]::new()
  $psi.FileName = $python
  $psi.WorkingDirectory = $repo
  $psi.UseShellExecute = $false
  $psi.CreateNoWindow = $true
  $psi.RedirectStandardOutput = $true
  $psi.RedirectStandardError = $true
  $psi.RedirectStandardInput = $true
  $psi.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
  $psi.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
  foreach ($arg in $argList) { [void]$psi.ArgumentList.Add([string]$arg) }

  $proc = [System.Diagnostics.Process]::Start($psi)
  $proc.StandardInput.Close()
  $stdoutTask = $proc.StandardOutput.ReadToEndAsync()
  $stderrTask = $proc.StandardError.ReadToEndAsync()
  $finished = $proc.WaitForExit(55000)
  if (-not $finished) {
    try { $proc.Kill($true) } catch { }
    Write-FailureReceipt 'BRIDGE_TIMEOUT' $markerText $agentId
  }
  $stdout = $stdoutTask.GetAwaiter().GetResult()
  $stderr = $stderrTask.GetAwaiter().GetResult()

  $lastLine = ''
  foreach ($line in ($stdout -split "`r?`n")) {
    if ($line.Trim()) { $lastLine = $line.Trim() }
  }
  if (-not $lastLine) {
    $detail = if ($stderr.Trim()) { $stderr.Trim().Split("`n")[-1].Trim() } else { "exit=$($proc.ExitCode)" }
    Write-FailureReceipt ("BRIDGE_NO_OUTPUT:" + $detail) $markerText $agentId
  }
  $receipt = $null
  try { $receipt = $lastLine | ConvertFrom-Json } catch { $receipt = $null }
  if ($null -eq $receipt) {
    Write-FailureReceipt 'BRIDGE_BAD_JSON' $markerText $agentId
  }
  Write-Output $lastLine
  if ([bool]$receipt.dispatched) { exit 0 }
  exit 1
} catch {
  Write-FailureReceipt ("ADAPTER_ERROR:" + $_.Exception.Message) $markerText $agentId
}
