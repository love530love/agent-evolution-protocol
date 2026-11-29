param([string]$ModelDir = "")
$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot ".." )).Path
if ([string]::IsNullOrWhiteSpace($ModelDir)) { $ModelDir = Join-Path $repo ".models\Qwen3-0.6B" }
$gpu = Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue
if (-not $gpu) { throw "CUDA/NVIDIA was not detected; refusing CPU fallback." }

# Project-local interpreter only.  Never fall back to a global python:
# this project's CUDA torch/transformers live in the dedicated venv.
$python = Join-Path $repo ".tools\qwen-venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $python)) {
    throw "Project-local Python not found at $python; refusing to use global python."
}

# runtime/local_model_cuda.py imports agent_evolution_protocol from src/.
# Add the project source explicitly instead of relying on an inherited
# PYTHONPATH, and restore the caller's value afterwards.
$src = Join-Path $repo "src"
if (-not (Test-Path -LiteralPath $src)) { throw "Project source not found at $src" }
$priorPythonPath = $env:PYTHONPATH
$exitCode = 1
try {
    $separator = [IO.Path]::PathSeparator
    $env:PYTHONPATH = if ($priorPythonPath) { "$src$separator$priorPythonPath" } else { $src }
    & $python (Join-Path $repo "runtime\local_model_cuda.py") --model-dir $ModelDir
    $exitCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $priorPythonPath
}
exit $exitCode
