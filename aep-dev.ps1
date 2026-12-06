#Requires -Version 7.0
# Development launcher: the pinned dev runtime, never a system Python.
#   .\aep-dev.ps1 -q                      # pytest with the dev runtime
#   .\aep-dev.ps1 -m agent_evolution_protocol coord-status
#   .\aep-dev.ps1 --doctor                # verify runtime + pytest
$ErrorActionPreference = 'Stop'

$repo = $PSScriptRoot
$python = Join-Path $repo '.tools/agent-runtime/Scripts/python.exe'
$src = Join-Path $repo 'src'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Development runtime missing: $python. Create .tools/agent-runtime (venv) with pytest installed; this launcher never falls back to system Python."
}

$env:PYTHONPATH = $src

if ($args.Count -eq 1 -and $args[0] -eq '--doctor') {
    $probe = & $python -c "import json,sys,pytest; print(json.dumps({'status':'VERIFIED','python':sys.version.split()[0],'pytest':pytest.__version__,'executable':sys.executable,'system_python_used':False}))"
    if ($LASTEXITCODE -ne 0) {
        @{ status = 'UNAVAILABLE'; runtime = $python; reason = 'pytest import failed'; system_python_used = $false } | ConvertTo-Json
        exit 2
    }
    $probe
    exit 0
}

if ($args.Count -ge 2 -and $args[0] -eq '-m') {
    & $python @args
    exit $LASTEXITCODE
}

& $python -m pytest @args
exit $LASTEXITCODE
