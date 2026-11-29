@echo off
setlocal EnableExtensions EnableDelayedExpansion
rem One-shot deploy entry: Windows equivalent of a Linux bootstrap script.
rem Double-click and choose a tier. No global Python for project work; no self-elevation.
set "AEP_PWSH="
for /f "delims=" %%P in ('where pwsh.exe 2^>nul') do if not defined AEP_PWSH set "AEP_PWSH=%%P"
if not defined AEP_PWSH if exist "%ProgramFiles%\PowerShell\7\pwsh.exe" set "AEP_PWSH=%ProgramFiles%\PowerShell\7\pwsh.exe"
if not defined AEP_PWSH (
  echo ERROR: PowerShell 7 pwsh.exe not found. Install it first. 1>&2
  exit /b 127
)

echo.
echo   AEP one-shot deploy
echo.
echo   1^) Core only       - CLI + coordination, no GPU needed  (recommended start)
echo   2^) Core + brain    - also verify local Qwen CUDA brain
echo   3^) Everything      - core + brain + tray controller
echo   4^) Core, custom bootstrap Python path
echo.
set "TIER="
set /p TIER=Select [1/2/3/4, default 1]: 
if "%TIER%"=="" set "TIER=1"

set "EXTRA="
if "%TIER%"=="2" set "EXTRA=-Tier brain"
if "%TIER%"=="3" set "EXTRA=-Tier all"
if "%TIER%"=="4" (
  set "BOOT="
  set /p BOOT=Path to bootstrap Python 3.10+: 
  set "EXTRA=-Tier core -BootstrapPython !BOOT!"
)
if "%TIER%"=="1" set "EXTRA=-Tier core"

"%AEP_PWSH%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\deploy-once.ps1" %EXTRA%
set "EC=%ERRORLEVEL%"
echo.
echo Deploy exit code: %EC%
echo Receipt: coordination\runtime\aep-deploy.receipt.json
echo.
pause
exit /b %EC%
