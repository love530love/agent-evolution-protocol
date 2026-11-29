#Requires -Version 7.0
<#!
.SYNOPSIS
One-shot deployment for a freshly cloned AEP workspace (Windows equivalent of
a Linux bootstrap script). Double-click deploy.cmd or run from PowerShell 7.

.DESCRIPTION
Installs in tiers, idempotently, with a JSON receipt:
  Core   : portable Python (SHA256-checked), workspace.json, capability venv,
           coordination bootstrap + doctor.
  Brain  : Qwen3-0.6B model + CUDA torch venv (optional, needs NVIDIA GPU).
  Tray   : start the tray controller and print the UAC step for the service.

Hard rules honoured:
  - no global Python for project work: a bootstrap Python is used ONLY to
    create the capability venv; everything else runs inside project venvs;
  - never self-elevates: the always-on service is left to install-aep-service.cmd
    and one human UAC click;
  - all paths relative to the repo root, no hardcoded drive letters;
  - each step is re-runnable and verifies before it writes.
#>
[CmdletBinding()]
param(
  [ValidateSet('core', 'brain', 'all')][string]$Tier = 'core',
  [string]$BootstrapPython = '',
  [switch]$SkipTray
)
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$ErrorActionPreference = 'Stop'
$repo = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
Set-Location $repo
$receipt = Join-Path $repo 'coordination' 'runtime' 'aep-deploy.receipt.json'
$steps = New-Object System.Collections.Generic.List[object]

function Step([string]$name, [scriptblock]$action) {
  $row = [ordered]@{ name = $name; at = [DateTime]::UtcNow.ToString('o'); ok = $false }
  try {
    $detail = & $action
    $row.ok = $true
    $row.detail = if ($detail) { [string]$detail } else { 'done' }
  } catch {
    $row.ok = $false
    $row.detail = $_.Exception.Message
    $row | Add-Member NoteProperty failed $true
    $steps.Add([pscustomobject]$row)
    throw "STEP_FAILED [$name]: $($_.Exception.Message)"
  }
  $steps.Add([pscustomobject]$row)
}

function Save-Receipt([string]$status) {
  # Materialise the generic list into a plain array before embedding it in an
  # ordered dictionary: passing List[object] directly throws "Argument types
  # do not match" on some 7.x builds.
  $stepArray = [object[]]$steps.ToArray()
  $payload = [ordered]@{
    schema = 'aep-deploy-receipt-v1'
    status = $status
    tier = $Tier
    repo = $repo
    at = [DateTime]::UtcNow.ToString('o')
    steps = $stepArray
  }
  $dir = Split-Path -Parent $receipt
  if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
  $payload | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $receipt -Encoding utf8
}

try {
  # -- 0. prerequisites --------------------------------------------------
  Step 'powershell7' {
    $v = $PSVersionTable.PSVersion
    if ($v.Major -lt 7) { throw "PowerShell 7 required, got $v" }
    "pwsh $v"
  }

  # A bootstrap CPython is needed only to CREATE the capability venv, because
  # the pinned portable Python is core-stdlib-only (no venv module).
  $boot = $BootstrapPython
  if (-not $boot) { $boot = (Get-Command python.exe -ErrorAction SilentlyContinue).Source }
  if (-not $boot -or -not (Test-Path -LiteralPath $boot)) {
    throw "No bootstrap Python found. Install CPython 3.10+ or pass -BootstrapPython <path>. It is used ONLY to create the venv; project work stays inside venvs."
  }
  Step 'bootstrap_python' { "using $boot (venv creation only)" }

  # -- 1. core -----------------------------------------------------------
  Step 'portable_python' {
    & (Join-Path $PSScriptRoot 'install-portable-python.ps1') -Install
    if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "install-portable-python failed: $LASTEXITCODE" }
    'portable python installed and SHA256-verified'
  }

  Step 'workspace_config' {
    $cfg = Join-Path $repo '.aep' 'workspace.json'
    if (Test-Path -LiteralPath $cfg) { return 'already present' }
    $tpl = Join-Path $repo '.aep' 'workspace.example.json'
    if (-not (Test-Path -LiteralPath $tpl)) { throw "template missing: $tpl" }
    $dir = Split-Path -Parent $cfg
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    Copy-Item -LiteralPath $tpl -Destination $cfg
    'created from example (relative paths)'
  }

  Step 'capability_runtime' {
    $target = Join-Path $repo '.tools' 'agent-runtime'
    $venvPy = Join-Path $target 'Scripts' 'python.exe'
    if (Test-Path -LiteralPath $venvPy) { return 'already present' }
    # install-capability-runtime uses SupportsShouldProcess; it has no custom
    # -Install switch.  Passing that stale switch made a fresh deployment fail
    # at PowerShell parameter binding before the venv could be created.
    # Confirm:$false keeps this orchestrator non-interactive while preserving
    # the child script's standard -WhatIf support for direct use.
    & (Join-Path $PSScriptRoot 'install-capability-runtime.ps1') -Python $boot -EnvironmentPath $target -Confirm:$false
    if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "install-capability-runtime failed: $LASTEXITCODE" }
    'capability venv created inside .tools/'
  }

  $venvPy = Join-Path $repo '.tools' 'agent-runtime' 'Scripts' 'python.exe'
  if (-not (Test-Path -LiteralPath $venvPy)) { throw "capability runtime missing after install: $venvPy" }
  $env:PYTHONPATH = (Join-Path $repo 'src') + [IO.Path]::PathSeparator + $env:PYTHONPATH

  Step 'coord_bootstrap' {
    & $venvPy -I -B -m agent_evolution_protocol --coord-root (Join-Path $repo 'coordination') coord-bootstrap
    if ($LASTEXITCODE -ne 0) { throw "coord-bootstrap failed: $LASTEXITCODE" }
    'coordination directories initialised'
  }

  Step 'doctor' {
    & $venvPy -I -B -m agent_evolution_protocol --coord-root (Join-Path $repo 'coordination') doctor | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "doctor failed: $LASTEXITCODE" }
    'doctor passed'
  }

  # -- 2. optional brain -------------------------------------------------
  if ($Tier -in @('brain', 'all')) {
    Step 'local_model' {
      $dest = Join-Path $repo '.models' 'Qwen3-0.6B' 'model.safetensors'
      if (Test-Path -LiteralPath $dest) { return 'already present' }
      & (Join-Path $PSScriptRoot 'install-model.ps1')
      if ($LASTEXITCODE -ne 0 -and $null -ne $LASTEXITCODE) { throw "install-model failed: $LASTEXITCODE" }
      'model downloaded'
    }
    Step 'qwen_cuda_venv' {
      $qpy = Join-Path $repo '.tools' 'qwen-venv' 'Scripts' 'python.exe'
      if (-not (Test-Path -LiteralPath $qpy)) {
        throw "Qwen venv not installed. Follow requirements/local-brain.txt: create .tools/qwen-venv, install CUDA torch from the cu126 index, then transformers==5.24.0 and accelerate==1.16.0. Never use global python."
      }
      & $qpy (Join-Path $repo '.tools' 'verify_local_brain.py') | Out-Null
      if ($LASTEXITCODE -ne 0) { throw "local brain verification failed: $LASTEXITCODE" }
      'CUDA brain verified'
    }
  }

  # -- 3. optional tray --------------------------------------------------
  if ($Tier -eq 'all' -and -not $SkipTray) {
    Step 'tray_assets' {
      foreach ($f in @('assets\aep-tray.ico', 'scripts\aep-tray.ps1', 'scripts\aep-tray.strings.json')) {
        if (-not (Test-Path -LiteralPath (Join-Path $repo $f))) { throw "missing tray asset: $f" }
      }
      'tray assets present'
    }
    Step 'tray_start' {
      $vbs = Join-Path $repo 'start-aep-tray.vbs'
      Start-Process -FilePath 'wscript.exe' -ArgumentList ('"' + $vbs + '"') | Out-Null
      'tray launched (service install still needs install-aep-service.cmd + UAC)'
    }
  }

  Save-Receipt 'SUCCESS'
  Write-Output "DEPLOY_SUCCESS tier=$Tier receipt=$receipt"
  if ($Tier -eq 'all') {
    Write-Output 'NEXT: double-click install-aep-service.cmd and accept UAC to enable the always-on service.'
  }
  exit 0
} catch {
  Save-Receipt 'FAILED'
  [Console]::Error.WriteLine("DEPLOY_FAILED: $($_.Exception.Message)")
  exit 1
}
