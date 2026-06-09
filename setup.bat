@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo ===== TC Sync - Forste gangs oppsett =====
echo.

:: --- Find Python ---
set PYTHON_CMD=

py --version >nul 2>&1
if %errorlevel% equ 0 set PYTHON_CMD=py && goto :python_found

python --version >nul 2>&1
if %errorlevel% equ 0 set PYTHON_CMD=python && goto :python_found

python3 --version >nul 2>&1
if %errorlevel% equ 0 set PYTHON_CMD=python3 && goto :python_found

echo Python ble ikke funnet automatisk.
echo.
echo Skriv inn full sti til python.exe, for eksempel:
echo   C:\Python313\python.exe
echo   C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python313\python.exe
echo.
set /p PYTHON_CMD=Python-sti: 
if "%PYTHON_CMD%"=="" goto :no_python
"%PYTHON_CMD%" --version >nul 2>&1
if errorlevel 1 goto :bad_python
goto :python_found

:no_python
echo Avbrutt.
pause
exit /b 1

:bad_python
echo.
echo FEIL: Kunne ikke kjore Python med angitt sti.
echo Sjekk at stien er riktig og at Python er installert.
pause
exit /b 1

:python_found
echo Bruker Python: %PYTHON_CMD%
echo %PYTHON_CMD%>python_cmd.txt
echo.

:: --- Install packages ---
echo Installerer nodvendige pakker...
%PYTHON_CMD% -m pip install requests fastapi uvicorn
if errorlevel 1 goto :pip_failed
echo.
echo Pakker installert.
echo.
goto :ask_credentials

:pip_failed
echo.
echo FEIL: Kunne ikke installere pakker.
echo Sjekk internettilkobling og prov igjen.
pause
exit /b 1

:ask_credentials
echo Skriv inn Trimble Client ID og trykk Enter:
echo (OAuth-klient-ID fra Trimble Developer Portal)
set /p CLIENT_ID=Client ID: 
if "%CLIENT_ID%"=="" goto :no_client_id
echo %CLIENT_ID%>client_id.txt
echo.

echo Skriv inn Trimble klienthemmelighet og trykk Enter:
set /p SECRET=Hemmelighet: 
if "%SECRET%"=="" goto :no_secret
echo %SECRET%>.secret
echo.

echo Oppsett fullfort.
echo Python-kommando lagret i python_cmd.txt
echo Client ID lagret i client_id.txt
echo Hemmelighet lagret i .secret
echo.
echo Du kan na starte appen ved a dobbeltklikke start.bat
echo.
pause
exit /b 0

:no_client_id
echo FEIL: Client ID kan ikke vaere tom.
pause
exit /b 1

:no_secret
echo FEIL: Hemmeligheten kan ikke vaere tom.
pause
exit /b 1
