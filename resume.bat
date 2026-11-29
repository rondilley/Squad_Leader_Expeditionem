@echo off
rem Go on with the newest saved game in the 3D window. The save file gives the scenario,
rem the seed, and the computer opponent, and the game goes on saving to the same file.
cd /d "%~dp0"
set "LAST="
for /f "delims=" %%f in ('dir /b /o-d "runs\games\*.jsonl" 2^>nul') do if not defined LAST set "LAST=%%f"
if not defined LAST (
    echo There is no saved game in runs\games.
    pause
    exit /b 1
)
echo Resuming runs\games\%LAST%
"venv\Scripts\python.exe" -m slcli.main window3d --resume "runs\games\%LAST%"
if errorlevel 1 pause
