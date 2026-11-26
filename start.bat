@echo off
rem SampleScope - start the screen bridge + audio and open the page.
rem Change MPC_IP if your MPC Sample is not at the USB-network default address.
cd /d "%~dp0"
title SampleScope
set "MPC_IP=192.168.155.1"
where py >nul 2>nul && (set "PY=py") || (set "PY=python")
if "%MPC_RSCR_PASSWORD%"=="" set /p MPC_RSCR_PASSWORD=Remote Screen password (shown on the MPC under MIDI Config ^> Dev Enhancements): 
%PY% screen_bridge.py %MPC_IP% %*
pause
