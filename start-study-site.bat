@echo off
setlocal
cd /d "%~dp0"
if not exist "LectureNote\.venv\Scripts\python.exe" (
    echo Run LectureNote\setup.bat first.
    pause
    exit /b 1
)
"LectureNote\.venv\Scripts\python.exe" -X utf8 study_site.py
if errorlevel 1 pause
