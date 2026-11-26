@echo off
setlocal
cd /d "%~dp0"
if not exist "LectureNote\.venv\Scripts\python.exe" (
    echo Set up LectureNote with LectureNote\setup.bat first.
    pause
    exit /b 1
)
"LectureNote\.venv\Scripts\python.exe" -X utf8 "lecture_manager.py"
if errorlevel 1 pause
