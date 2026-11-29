@echo off
rem Start a game in the 3D window: you play the Russians of lib01 against the normal computer opponent.
cd /d "%~dp0"
"venv\Scripts\python.exe" -m slcli.main window3d --scenario lib01_grain_office --agent normal
if errorlevel 1 pause
