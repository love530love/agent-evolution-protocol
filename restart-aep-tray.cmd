@echo off
setlocal EnableExtensions DisableDelayedExpansion
rem Request a safe tray restart.  This file never enumerates or kills processes:
rem an existing mutex owner must exit itself from the tray menu first.
rem AEP-CoreHost is untouched.
set "AEP_PWSH_OVERRIDE=%AEP_PWSH%"
set "AEP_PWSH="
if defined AEP_PWSH_OVERRIDE if exist "%AEP_PWSH_OVERRIDE%" set "AEP_PWSH=%AEP_PWSH_OVERRIDE%"
if defined AEP_PWSH goto :pwsh_ready
if exist "%ProgramW6432%\PowerShell\7\pwsh.exe" set "AEP_PWSH=%ProgramW6432%\PowerShell\7\pwsh.exe"
if not defined AEP_PWSH if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" set "AEP_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
if not defined AEP_PWSH if exist "%ProgramFiles%\PowerShell\7-preview\pwsh.exe" set "AEP_PWSH=%ProgramFiles%\PowerShell\7-preview\pwsh.exe"
if not defined AEP_PWSH if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe" set "AEP_PWSH=%LOCALAPPDATA%\Microsoft\WindowsApps\pwsh.exe"
if not defined AEP_PWSH for /f "delims=" %%P in ('where pwsh.exe 2^>nul') do if not defined AEP_PWSH set "AEP_PWSH=%%P"
if not defined AEP_PWSH (
  echo ERROR: PowerShell 7 pwsh.exe not found. Set AEP_PWSH to pwsh.exe. 1>&2
  exit /b 127
)
:pwsh_ready
for %%P in ("%AEP_PWSH%") do if /I not "%%~nxP"=="pwsh.exe" (
  echo ERROR: AEP_PWSH must name pwsh.exe. 1>&2
  exit /b 127
)

set "AEP_MUTEX=Local\AEP-Tray-Controller-SingleInstance"
"%AEP_PWSH%" -NoLogo -NoProfile -NonInteractive -Command "$name=$args[0]; $mutex=$null; $owned=$false; try { $created=$false; $mutex=[System.Threading.Mutex]::new($false,$name,[ref]$created); try { $owned=$mutex.WaitOne(0) } catch [System.Threading.AbandonedMutexException] { $owned=$true }; if ($owned) { exit 0 } else { exit 23 } } finally { if ($owned -and $null -ne $mutex) { $mutex.ReleaseMutex() }; if ($null -ne $mutex) { $mutex.Dispose() } }" "%AEP_MUTEX%"
set "AEP_MUTEX_STATUS=%ERRORLEVEL%"
if "%AEP_MUTEX_STATUS%"=="23" (
  echo SAFE_RESTART_REFUSED: an AEP tray instance owns the mutex. 1>&2
  echo Use its Exit tray menu item, then run this command again. No process was killed. 1>&2
  exit /b 23
)
if not "%AEP_MUTEX_STATUS%"=="0" (
  echo ERROR: tray mutex probe failed with %AEP_MUTEX_STATUS%. No launch attempted. 1>&2
  exit /b %AEP_MUTEX_STATUS%
)

echo No tray mutex owner observed. Starting repository-local tray launcher...
start "" wscript.exe "%~dp0start-aep-tray.vbs"
if errorlevel 1 (
  echo ERROR: wscript launch request failed. 1>&2
  exit /b 1
)
echo LAUNCH_REQUESTED: verify the AEP icon appears in the system tray.
echo This proves neither Core health nor desktop message delivery.
exit /b 0
