@echo off
cd /d "%~dp0"
title LANDrop
where py >nul 2>nul && (py landrop.py) || (python landrop.py)
pause
