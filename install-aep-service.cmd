@echo off
setlocal EnableExtensions
rem Double-click entry. Requests UAC elevation, then installs the always-on AEP Core Host.
rem Must launch PowerShell 7 (pwsh.exe): bootstrap-elevate.ps1 has #Requires -Version 7.0.
rem Windows PowerShell 5.1 (powershell.exe) rejects that directive.

set "AEP_PWSH="
for /f "delims=" %%P in ('where pwsh.exe 2^>nul') do if not defined AEP_PWSH set "AEP_PWSH=%%P"
if not defined AEP_PWSH if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" set "AEP_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
if not defined AEP_PWSH (
  echo ERROR: PowerShell 7 pwsh.exe not found on PATH. 1>&2
  exit /b 127
)

echo Requesting administrator privileges via UAC...
echo A UAC prompt will appear. Please click Yes.
echo.

"%AEP_PWSH%" -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\bootstrap-elevate.ps1"
set "EC=%ERRORLEVEL%"

echo.
echo Installer exit code: %EC%
echo Read the receipt: coordination\runtime\aep-service-install.receipt.json
echo.
pause
exit /b %EC%
