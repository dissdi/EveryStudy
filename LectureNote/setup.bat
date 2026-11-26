@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>&1
if %errorlevel% neq 0 (echo Python 3.11+ is required. Install Python and retry.& pause & exit /b 1)
py -3 -m venv .venv
if errorlevel 1 (echo Could not create virtual environment.& pause & exit /b 1)
call .venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements.txt
if errorlevel 1 (echo Could not install dependencies.& pause & exit /b 1)
where ffmpeg >nul 2>&1
if errorlevel 1 (
  echo WARNING: FFmpeg not found. Run: winget install Gyan.FFmpeg
)
if not exist .env copy .env.example .env
if not exist outputs mkdir outputs
python -m compileall -q app
if errorlevel 1 (echo Python syntax check failed.& pause & exit /b 1)
echo.
echo Installation complete.
echo 1. Edit .env: set OPENAI_API_KEY
 echo 2. Check config\timetable.yaml
 echo 3. Run start.bat
pause
