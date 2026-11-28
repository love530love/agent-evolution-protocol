param(
  [Parameter(Mandatory = $true)][string]$Agent,
  [Parameter(Mandatory = $true)][string]$ProcessName,
  [Parameter(Mandatory = $true)][string]$ExpectedPath,
  # Not Mandatory: a non-ASCII title travels in -ParamFile (see uia_argv.py),
  # and mandatory binding runs before the override below.  Emptiness is
  # rejected explicitly after the override instead.
  [string]$ExpectedTitle = '',
  [string[]]$AllowedExeRoots = @(),
  [switch]$AllowUnknownPath,
  [switch]$AllowAnyPath,
  [switch]$ObserveOnly,
  [string]$ParamFile = ''
)

$ErrorActionPreference = 'Stop'
if ($ParamFile -and (Test-Path -LiteralPath $ParamFile)) {
  $overrides = [IO.File]::ReadAllText($ParamFile, [Text.Encoding]::UTF8) | ConvertFrom-Json
  foreach ($property in $overrides.PSObject.Properties) {
    Set-Variable -Name $property.Name -Value $property.Value -Scope Script
  }
}
. (Join-Path $PSScriptRoot 'uia_path_match.ps1')
. (Join-Path $PSScriptRoot 'uia_window_find.ps1')
# The receipt echoes the window title; without this its CJK arrives as "?".
try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch { }
if (-not $ExpectedTitle) {
  throw 'EXPECTED_TITLE_REQUIRED: an exact window title is required to anchor the existing session'
}
$candidates = @(Get-AepVisibleWindows -ProcessName $ProcessName | Where-Object {
  if (-not [string]::Equals($_.Title, $ExpectedTitle, [StringComparison]::Ordinal)) { return $false }
  if ($AllowAnyPath) { return $true }
  $pathMatch = Test-AepExecutablePath -ActualPath $_.Path -ExpectedPath $ExpectedPath -AllowedRoots $AllowedExeRoots
  return [bool]($pathMatch.Match -or ($AllowUnknownPath -and -not $_.Path))
})
if ($candidates.Count -ne 1) {
  throw "WINDOW_NOT_UNIQUE: $Agent has $($candidates.Count) matching visible windows; no input dispatched"
}
$target = $candidates[0]
$targetPath = [string]$target.Path
$targetPathMatch = if ($AllowAnyPath) { $null } else {
  Test-AepExecutablePath -ActualPath $targetPath -ExpectedPath $ExpectedPath -AllowedRoots $AllowedExeRoots
}
$wincli = $env:AEP_WINCLI_PATH
$wincliObserved = $false
if ($wincli) {
  if (-not (Test-Path -LiteralPath $wincli -PathType Leaf)) {
    throw "WINCLI_NOT_FOUND: $wincli"
  }
  # Observation only. CLI controls are not used for task injection; its exit
  # code cannot prove that the agent read or accepted a task.
  $snapshot = & $wincli window find --title $target.Title 2>&1
  if ($LASTEXITCODE -ne 0) {
    throw "WINCLI_WINDOW_FIND_FAILED: $Agent"
  }
  $wincliObserved = $true
}

$activated = $false
if (-not $ObserveOnly) {
  Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class AepWindowFocus {
  [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr hWnd, int nCmdShow);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hWnd);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hWnd, IntPtr processId);
  [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
  [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool fAttach);
}
'@
  [void][AepWindowFocus]::ShowWindowAsync($target.Hwnd, 9)
  $targetThread = [AepWindowFocus]::GetWindowThreadProcessId($target.Hwnd, [IntPtr]::Zero)
  $currentThread = [AepWindowFocus]::GetCurrentThreadId()
  $foreground = [AepWindowFocus]::GetForegroundWindow()
  $foregroundThread = if ($foreground -ne [IntPtr]::Zero) {
    [AepWindowFocus]::GetWindowThreadProcessId($foreground, [IntPtr]::Zero)
  } else { 0 }
  $attachedTarget = $false
  $attachedForeground = $false
  if ($targetThread -and $currentThread -and $targetThread -ne $currentThread) {
    $attachedTarget = [AepWindowFocus]::AttachThreadInput($currentThread, $targetThread, $true)
  }
  if ($foregroundThread -and $currentThread -and $foregroundThread -ne $currentThread -and
      $foregroundThread -ne $targetThread) {
    $attachedForeground = [AepWindowFocus]::AttachThreadInput($currentThread, $foregroundThread, $true)
  }
  try {
    [void][AepWindowFocus]::BringWindowToTop($target.Hwnd)
    $activated = [AepWindowFocus]::SetForegroundWindow($target.Hwnd)
  } finally {
    if ($attachedForeground) { [void][AepWindowFocus]::AttachThreadInput($currentThread, $foregroundThread, $false) }
    if ($attachedTarget) { [void][AepWindowFocus]::AttachThreadInput($currentThread, $targetThread, $false) }
  }
  if ($activated) {
    Start-Sleep -Milliseconds 120
    $activated = ([AepWindowFocus]::GetForegroundWindow() -eq $target.Hwnd)
  }
  if (-not $activated) {
    throw "WINDOW_FOCUS_DENIED: $Agent window observed, but Windows rejected foreground activation; task was not delivered"
  }
}

[pscustomobject]@{
  status = if ($ObserveOnly) { 'window-observed' } else { 'focus-attempted' }
  agent = $Agent
  pid = $target.Pid
  title = $target.Title
  executable = $targetPath
  path_match_mode = if ($AllowAnyPath) { 'any-path' } else { $targetPathMatch.Mode }
  path_matched_root = if ($AllowAnyPath) { '' } else { $targetPathMatch.Root }
  wincli_observed = $wincliObserved
  foreground_request_accepted = $activated
  task_delivered = $false
  agent_accepted = $false
} | ConvertTo-Json -Compress
