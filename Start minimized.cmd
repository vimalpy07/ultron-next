@echo off
pushd "%~dp0" || exit /b 1
start "ULTRON NEXT" /min python -B "%~dp0start.py"
popd
