@echo off
title Coldout
cd /d "%~dp0"
python run.py
rem Keep the window open only when Coldout couldn't start (exit code 3), so the message can be read.
rem When a newer Coldout replaces this one, this window just closes.
if errorlevel 3 if not errorlevel 4 pause
