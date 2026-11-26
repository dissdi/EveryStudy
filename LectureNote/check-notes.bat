@echo off
setlocal
pushd "%~dp0" || exit /b 2
if not exist ".venv\Scripts\python.exe" (
    echo Python environment not found. Run setup.bat first.
    popd
    exit /b 2
)
".venv\Scripts\python.exe" -X utf8 -B -m harness.check_notes %*
set "check_exit=%errorlevel%"
popd
exit /b %check_exit%
