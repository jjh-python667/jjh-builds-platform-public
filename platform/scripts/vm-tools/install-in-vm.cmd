@echo off
setlocal
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy RemoteSigned -File "%~dp0install-in-vm.ps1"
set "result=%ERRORLEVEL%"
if not "%result%"=="0" echo Setup stopped with exit code %result%. Read VM-Tools-README.md.
pause
exit /b %result%
