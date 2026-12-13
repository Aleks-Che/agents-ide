@echo off
setlocal EnableExtensions DisableDelayedExpansion

set "EXIT_CODE=1"
set "PAUSE_ON_EXIT=1"
if not "%~1"=="" set "PAUSE_ON_EXIT="

pushd "%~dp0backend"
if errorlevel 1 goto finish

where uv.exe >nul 2>&1
if errorlevel 1 (
  echo ERROR: uv was not found in PATH. Install uv and run this script again.
  goto failed
)

if not "%~1"=="" goto cli

set "UI_DIR=%~dp0frontend\dist"
if defined AGENTS_IDE_FRONTEND_DIR set "UI_DIR=%AGENTS_IDE_FRONTEND_DIR%"
if exist "%UI_DIR%\index.html" goto launch
if defined AGENTS_IDE_FRONTEND_DIR (
  echo ERROR: AGENTS_IDE_FRONTEND_DIR must contain a built UI with index.html.
  goto failed
)

where npm.cmd >nul 2>&1
if errorlevel 1 (
  echo ERROR: The UI needs building. Install Node.js 22.12+ in the 22.x series with npm 10-11.
  goto failed
)

echo Building the interface...
cd /d "%~dp0frontend"
if errorlevel 1 goto failed
call npm.cmd ci
if errorlevel 1 goto command_failed
call npm.cmd run build
if errorlevel 1 goto command_failed

:launch
cd /d "%~dp0backend"
if errorlevel 1 goto failed
echo Starting Agents IDE...
uv.exe run --locked --no-dev agents-ide start
if errorlevel 1 goto command_failed

echo.
echo Sign-in code ^(valid for five minutes^):
uv.exe run --locked --no-dev agents-ide auth pair-code
if errorlevel 1 goto command_failed

if not defined AGENTS_IDE_PORT set "AGENTS_IDE_PORT=8765"
echo.
echo Open http://127.0.0.1:%AGENTS_IDE_PORT% in your browser.
start "" "http://127.0.0.1:%AGENTS_IDE_PORT%"
echo You can close this window. Agents IDE will keep running in the background.
echo To stop it, run: start.cmd stop
set "EXIT_CODE=0"
goto done

:cli
cd /d "%~dp0backend"
if errorlevel 1 goto failed
uv.exe run --locked --no-dev agents-ide %*
set "EXIT_CODE=%ERRORLEVEL%"
goto done

:command_failed
set "EXIT_CODE=%ERRORLEVEL%"
echo.
echo ERROR: The command failed with exit code %EXIT_CODE%.
echo For service errors, run: start.cmd logs
goto done

:failed
set "EXIT_CODE=1"

:done
popd

:finish
if defined PAUSE_ON_EXIT pause
endlocal & exit /b %EXIT_CODE%
