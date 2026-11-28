@echo off
title Nifty 50 SMC Liquidity Sweep Bot (Production)
color 0A
cd /d "%~dp0"

echo ===============================================================================
echo   [IN] NIFTY 50 SMC LIQUIDITY SWEEP & STOP-HUNT OPTION BOT
echo ===============================================================================
echo.
echo Starting bot via Python 3.11...
echo Press Ctrl+C in this window anytime to gracefully halt the bot.
echo.
c:\shubham\Python311\python.exe main.py
pause
