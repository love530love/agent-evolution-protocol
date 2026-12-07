param(
  [Parameter(Mandatory = $true)][ValidatePattern('^[a-z][a-z0-9_-]{0,63}$')][string]$Agent,
  [string]$SessionId = '',
  [ValidateRange(1, 120)][int]$TtlMinutes = 30,
  [string]$WorkspaceId = ''
)

# The one-command, shared-workspace entry point for agents without a custom
# desktop adapter.  It announces availability and shows only this agent's
# directed handoffs; it does not poll, launch a new chat, or claim work.
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$env:PYTHONIOENCODING = 'utf-8'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$env:PYTHONPATH = (Join-Path $repoRoot 'src') + [IO.Path]::PathSeparator + $env:PYTHONPATH
# Resolve the interpreter the same way every other entry point does: the
# repository's own runtime first.  `Get-Command python` picks up whatever the
# host PATH happens to hold, which is exactly the non-reproducible "works on my
# machine" failure that the portable runtime exists to remove -- and on a fresh
# clone it can silently pick a base interpreter that cannot import this package.
$python = $null
$portableRoot = Join-Path $repoRoot '.tools\portable-python'
if (Test-Path -LiteralPath $portableRoot -PathType Container) {
  $python = Get-ChildItem -LiteralPath $portableRoot -Filter 'python.exe' -Recurse -Depth 1 -ErrorAction SilentlyContinue |
    Where-Object { $_.DirectoryName -match 'python-[0-9.]+-win-amd64$' } |
    Sort-Object FullName -Descending | Select-Object -First 1 -ExpandProperty FullName
}
if (-not $python) {
  $venvPython = Join-Path $repoRoot '.tools\agent-runtime\Scripts\python.exe'
  if (Test-Path -LiteralPath $venvPython -PathType Leaf) { $python = $venvPython }
}
if (-not $python) {
  $python = (Get-Command python -ErrorAction Stop).Source
}
$coordination = Join-Path $repoRoot 'coordination'
$bridge = Join-Path $repoRoot 'src\agent_evolution_protocol\coordination'

# An explicit workspace may only be joined after its existing binding is
# validated. A failed validation aborts before presence or inbox access.
if ($PSBoundParameters.ContainsKey('WorkspaceId')) {
  & $python -m agent_evolution_protocol.coordination.workspace_join `
    --coord-root $coordination --project-root $repoRoot --workspace-id $WorkspaceId `
    --agent $Agent --session-id $SessionId
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

& $python -m agent_evolution_protocol.coordination.presence signal `
  --root $coordination --agent $Agent --state online --source shared-workspace `
  --session-id $SessionId --ttl-minutes $TtlMinutes
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

& $python -m agent_evolution_protocol.coordination.handoff_worker `
  --action inbox --root $coordination --bridge-root $bridge --agent $Agent
exit $LASTEXITCODE
