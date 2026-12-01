@echo off
setlocal
set "JJH_VM_SETUP_ROOT=%~dp0"
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -Command "$p=Join-Path $env:JJH_VM_SETUP_ROOT '02_clone_randomize.ps1'; if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { exit 2 }; if ((Get-CimInstance Win32_ComputerSystem).Model -notmatch 'VirtualBox') { Write-Error 'Run inside the VirtualBox Windows guest.'; exit 3 }; try { $arg='-NoProfile -ExecutionPolicy RemoteSigned -File '+[char]34+$p+[char]34; $process=Start-Process -FilePath (Join-Path $PSHOME 'powershell.exe') -Verb RunAs -ArgumentList $arg -Wait -PassThru -ErrorAction Stop; exit $process.ExitCode } catch { Write-Error $_; exit 1 }"
set "JJH_VM_SETUP_RC=%errorlevel%"
pause
exit /b %JJH_VM_SETUP_RC%
