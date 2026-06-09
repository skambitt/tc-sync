@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.

if not exist python_cmd.txt goto :no_setup
if not exist .secret goto :no_setup
if not exist client_id.txt goto :no_setup

set /p PYTHON_CMD=<python_cmd.txt
set /p TRIMBLE_CLIENT_SECRET=<.secret
set /p TRIMBLE_CLIENT_ID=<client_id.txt
start http://localhost:8765
echo Starter TC Sync... (lukk dette vinduet for a stoppe)
echo.
%PYTHON_CMD% -m uvicorn server:app --port 8765 --host 127.0.0.1
echo.
echo Server stoppet. Trykk en tast for a lukke.
pause >nul
exit /b 0

:no_setup
echo FEIL: Oppsett ikke fullfort.
echo Kjor setup.bat for a sette opp verktoyot forst.
echo.
pause
exit /b 1
