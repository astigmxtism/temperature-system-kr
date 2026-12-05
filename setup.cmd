@echo off
chcp 65001 >nul
setlocal
pushd "%~dp0" || exit /b 1
if not exist ".venv\Scripts\python.exe" (
    py -3.12 -m venv .venv || goto failed
)
if not exist "dist\tempcontrol-1.0-py3-none-any.whl" (
    echo Wheel not found in dist. Use the distribution archive or build the wheel.
    goto failed
)
".venv\Scripts\python.exe" -m pip install "dist\tempcontrol-1.0-py3-none-any.whl" || goto failed
".venv\Scripts\python.exe" -m tempcontrol.app --init || goto failed
echo Start run.cmd to open the application.
popd
pause
exit /b 0

:failed
echo Setup did not finish. See README.md.
popd
pause
exit /b 1
