@echo off
setlocal EnableExtensions
rem Fallback launcher for the AEP tray controller. A brief console flash is normal.
rem For a fully hidden launch use start-aep-tray.vbs instead.
set "AEP_PWSH="
for /f "delims=" %%P in ('where pwsh.exe 2^>nul') do if not defined AEP_PWSH set "AEP_PWSH=%%P"
if not defined AEP_PWSH if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" set "AEP_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
if not defined AEP_PWSH (
  echo ERROR: PowerShell 7 pwsh.exe not found. 1>&2
  exit /b 127
)
start "" /min "%AEP_PWSH%" -Sta -NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File "%~dp0scripts\aep-tray.ps1"
exit /b 0
