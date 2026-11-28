@echo off
title SD_ALGO_2 - BACKTEST
cd /d "%~dp0"
set "PY_CMD=c:\shubham\Python311\python.exe"
if not exist "%PY_CMD%" set "PY_CMD=python"

echo === 1) Strategy lab: option buying / selling variants (cached real data) ===
%PY_CMD% -m backtest.option_lab
echo.
echo === 2) Replay of the LIVE bot code on the last 5 sessions (no orders) ===
%PY_CMD% replay_paper.py --days 5 --pricing model
pause
