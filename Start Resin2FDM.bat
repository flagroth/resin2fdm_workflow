@echo off
REM Starts the Resin2FDM workflow window on Windows.
REM Needs Python from python.org (Tk is included with it).
setlocal
cd /d "%~dp0"
where py >nul 2>nul && (py -3 "bin\launch.py" & goto :eof)
where python >nul 2>nul && (python "bin\launch.py" & goto :eof)
echo Python was not found.
echo Install it from https://www.python.org/downloads/ and tick "Add to PATH".
pause
