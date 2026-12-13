@echo off
setlocal DisableDelayedExpansion

if "%~1"=="" goto Default
if /I "%~1"=="StartView" goto Run
if /I "%~1"=="Inspect" goto Run
>&2 echo Usage: twinby-desktop.cmd [StartView^|Inspect] [PowerShell parameters]
exit /b 2

:Default
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0twinby-desktop.ps1" -Action StartView
exit /b %errorlevel%

:Run
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -File "%~dp0twinby-desktop.ps1" -Action %*
exit /b %errorlevel%
