@echo off
rem SampleScope - one-time install of the Python packages it needs.
cd /d "%~dp0"
where py >nul 2>nul && (set "PY=py") || (set "PY=python")
%PY% -m pip install -r requirements.txt
echo.
echo Done. Now double-click start.bat
pause
