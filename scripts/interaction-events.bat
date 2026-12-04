@echo off
cd /d "%~dp0.."
uv run interaction-events %*
if errorlevel 1 (
  echo.
  echo The script exited with an error. Check the output above for details.
  pause
)
