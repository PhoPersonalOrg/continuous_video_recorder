@echo off
REM Desktop (DDAGrab) + Debut Webcam + Interaction Events
REM Config: config_group_debut_ddagrab.yaml
cd /d "%~dp0.."
uv run recording-group --config config_group_debut_ddagrab.yaml %*

if %ERRORLEVEL% neq 0 (
    echo.
    echo The script exited with an error. Check the output above for details.
    pause
)
