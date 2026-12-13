@echo off
rem ==============================================================================
rem Myao Patch Bridge Launcher (start_patch_app.bat)
rem Keep this file ASCII-only: cmd.exe may misparse multi-byte text under the
rem Japanese code page and skip or break the following lines.
rem 1. Use only .venv\Scripts\python.exe (never the system python).
rem    When .venv is missing, run install_company.bat first to create it.
rem 2. Stop any process already listening on port 17345.
rem    No /T: taskkill /T would also kill the app servers that the old bridge
rem    started (Myao Control), and they must survive a restart of the bridge.
rem    The variable is BRIDGE_PORT, not PORT: child apps started from the bridge
rem    inherit the environment, and many of them listen on PORT when it is set.
rem 3. Set PYTHONPATH to src and start rep_patch, passing all arguments through.
rem ==============================================================================
setlocal
cd /d "%~dp0"

set "PYTHON_EXE=%~dp0.venv\Scripts\python.exe"
if not exist "%PYTHON_EXE%" (
  echo .venv was not found. Running install_company.bat ...
  call "%~dp0install_company.bat" /nopause
)
if not exist "%PYTHON_EXE%" (
  echo [Error] Failed to prepare .venv. Run install_company.bat and check the messages.
  pause
  exit /b 1
)

set "BRIDGE_PORT=17345"
for /f "tokens=5" %%P in ('netstat -ano -p tcp ^| findstr ":%BRIDGE_PORT%" ^| findstr "LISTENING"') do (
  taskkill /PID %%P /F >nul 2>&1
)

set "PYTHONPATH=%~dp0src"
"%PYTHON_EXE%" -m rep_patch %*
if errorlevel 1 (
  echo.
  echo [Error] Application failed to start.
  pause
)
