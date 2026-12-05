@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    echo Run setup.cmd first.
    popd
    pause
    exit /b 1
)
".venv\Scripts\python.exe" -m tempcontrol.app
set "result=%errorlevel%"
popd
if not "%result%"=="0" pause
exit /b %result%
