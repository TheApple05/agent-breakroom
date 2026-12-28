@echo off
setlocal
where uv >nul 2>&1
if errorlevel 1 (
  echo Install uv first from https://docs.astral.sh/uv/
  pause
  exit /b 1
)
uv run --locked --script "%~dp0plugins\agent-breakroom\breakroom.py"
if errorlevel 1 pause
