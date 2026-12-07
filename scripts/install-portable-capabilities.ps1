#Requires -Version 7.0
[CmdletBinding()]
param(
    # Extras come from pyproject.toml so the dependency pins keep exactly one
    # source of truth.  The core protocol itself is stdlib-only; these extras
    # are what the desktop dispatch path actually needs.
    [string[]]$Extras = @('windows', 'desktop', 'events'),
    # A site-packages directory that already contains pip.  The embeddable
    # distribution ships no pip, ensurepip or venv, so pip is borrowed for the
    # duration of the install and never copied into the runtime.
    [string]$PipDonor = '',
    [switch]$Install,
    [switch]$Force
)
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'runtime-common.ps1')
$spec = Get-AepRuntimeSpec $repo
$target = Join-Path $repo '.tools/portable-python' $spec.directory
$layer = Join-Path $target 'Lib/site-packages'
$donor = if ($PipDonor) { [IO.Path]::GetFullPath($PipDonor) } else { Join-Path $repo '.tools/agent-runtime/Lib/site-packages' }
$pyproject = Join-Path $repo 'pyproject.toml'

if (-not $Install) {
    [ordered]@{
        status = 'PLAN_ONLY'; runtime = $target; layer = $layer; extras = $Extras
        pip_donor = $donor; pip_donor_present = (Test-Path -LiteralPath (Join-Path $donor 'pip'))
        system_python_used = $false; writes = $false
        note = 'The layer is installed with --target into the portable runtime, so dependencies never reach a system interpreter.'
    } | ConvertTo-Json
    return
}

if (-not (Test-Path -LiteralPath $target -PathType Container)) {
    throw "Portable runtime missing: $target. Run scripts/install-portable-python.ps1 -Install first."
}
# Core integrity gate: never layer dependencies onto a runtime whose own files
# have drifted, or the receipt would vouch for content nobody verified.  With
# -Force the layer's own hashes are deliberately not consulted, because this run
# is the repair that would refresh them.
$hadLayer = Test-AepRuntime $target $spec -IgnoreLayer:$Force
if ($hadLayer -and -not $Force) {
    @{ status = 'LAYER_EXISTS'; layer = $layer; next = 're-run with -Force to reinstall the dependency layer' } | ConvertTo-Json
    return
}
$donorPip = Join-Path $donor 'pip'
if (-not (Test-Path -LiteralPath $donorPip -PathType Container)) {
    throw "No pip available at $donorPip. Point -PipDonor at any site-packages that contains pip; nothing is downloaded to the host."
}

# Resolve the extras to concrete requirement strings using the repository's own
# pyproject.toml.  tomllib is stdlib, so this needs no third-party parser.
$python = Join-Path $target 'python.exe'
$requirements = @(& $python -I -B -c @'
import json, sys, tomllib
from pathlib import Path
project = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))["project"]
extras = project["optional-dependencies"]
missing = [name for name in sys.argv[2:] if name not in extras]
if missing:
    raise SystemExit("unknown extras: " + ", ".join(missing))
print(json.dumps([req for name in sys.argv[2:] for req in extras[name]]))
'@ $pyproject @Extras)
if ($LASTEXITCODE -ne 0) { throw 'Could not read optional dependencies from pyproject.toml' }
$requirements = @(($requirements -join "`n") | ConvertFrom-Json)
if (-not $requirements.Count) { throw 'Resolved an empty requirement list; refusing to report success' }

New-Item -ItemType Directory -Force -Path $layer | Out-Null

# Run pip from the donor without importing it as the target runtime's site
# package: sys.path is extended for this one process only.
$bootstrap = @'
import sys
sys.path.insert(0, sys.argv[1])
from pip._internal.cli.main import main
raise SystemExit(main(sys.argv[2:]))
'@
$pipArgs = @('-c', $bootstrap, $donor, 'install', '--target', $layer, '--upgrade',
             '--no-compile', '--no-warn-script-location', '--disable-pip-version-check') + $requirements
& $python -I -B @pipArgs
if ($LASTEXITCODE -ne 0) { throw "pip install into the portable runtime failed with exit code $LASTEXITCODE" }

# Make the layer importable.  An embeddable distribution reads paths from the
# ``._pth`` file only: PYTHONPATH is ignored, and ``site`` is not imported at
# all, so neither the layer nor the ``.pth`` files inside it (pywin32 ships one
# that registers ``win32``/``Pythonwin`` and adds ``pywin32_system32`` to the
# DLL search path) would take effect.  Declaring ``import site`` is what makes a
# real package tree behave like a real package tree; ``-I`` at every entry point
# keeps user site-packages out of it.  This is a deliberate change to a pinned
# file, hence the receipt rewrite that follows.
$pth = Join-Path $target $spec.pth
$canonical = @('python313.zip', '.', '..\..\..\src', 'Lib\site-packages', 'import site')
$pthLines = @(Get-Content -LiteralPath $pth | ForEach-Object { $_.Trim() } | Where-Object { $_ })
$missingLines = @($canonical | Where-Object { $pthLines -notcontains $_ })
if ($missingLines.Count) {
    [IO.File]::WriteAllText($pth, (($canonical -join "`n") + "`n"), [Text.UTF8Encoding]::new($false))
}

# Prove the layer imports *before* recording it.  Importing is what makes
# comtypes generate its COM wrappers into ``comtypes/gen``, so the probe has to
# run first; otherwise the receipt would describe a directory that no longer
# matches the moment the runtime is used.
$probe = @'
import importlib, json, sys
names = json.loads(sys.argv[1])
loaded, failed = {}, {}
for name in names:
    try:
        importlib.import_module(name)
        loaded[name] = True
    except Exception as exc:
        failed[name] = f"{type(exc).__name__}: {exc}"
print(json.dumps({"loaded": sorted(loaded), "failed": failed, "sys_path_has_layer": any("site-packages" in p for p in sys.path)}))
raise SystemExit(0 if not failed else 1)
'@
$importNames = @('psutil', 'pywinauto', 'watchdog')
if ($Extras -contains 'desktop') { $importNames += 'mcp' }
$probeOut = & $python -I -B -c $probe ($importNames | ConvertTo-Json -Compress)
if ($LASTEXITCODE -ne 0) { throw "Capability layer installed but import failed: $probeOut" }

# Hash the layer file-by-file.  Generated caches are declared and excluded, so
# verification stays strict about shipped files without failing on content the
# packages legitimately write at import time.
$generated = @('**/__pycache__/**', 'comtypes/gen/**')
$files = @(Get-ChildItem -LiteralPath $layer -Recurse -File -Force | Where-Object {
    $rel = [IO.Path]::GetRelativePath($layer, $_.FullName).Replace('\', '/')
    -not (Test-AepGeneratedPath -RelativePath $rel -Patterns $generated)
} | Sort-Object FullName | ForEach-Object {
    @{ path = [IO.Path]::GetRelativePath($layer, $_.FullName).Replace('\', '/');
       sha256 = (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant() }
})
if ($files.Count -lt 10) { throw "Capability layer looks empty ($($files.Count) files); refusing to record it" }
@{ schema = 1; extras = $Extras; requirements = $requirements; pip_donor = $donor
   generated = $generated; files = $files } |
    ConvertTo-Json -Depth 6 | Set-Content -LiteralPath (Get-AepCapabilityReceiptPath $target) -Encoding utf8NoBOM
Update-AepRuntimeReceipt -Directory $target -Spec $spec | Out-Null

# Re-verify the whole runtime after the probe: a receipt that matches but cannot
# import is still a broken runtime, and an import that matches but left
# unrecorded content is still an unverified one.
$null = Test-AepRuntime $target $spec
@{
    status = 'INSTALLED'; runtime = $target; layer = $layer; extras = $Extras
    requirements = $requirements; files = $files.Count; generated = $generated
    probe = ($probeOut | ConvertFrom-Json); system_python_used = $false
} | ConvertTo-Json -Depth 5
