@echo off
setlocal
set "NODE_EXE=C:\Program Files\nodejs\node.exe"
if not exist "%NODE_EXE%" set "NODE_EXE=node"
pushd "%~dp0"
echo Starting Agent Relay UI on http://127.0.0.1:47121/ (loopback only).
echo Leave this window open while using the page.
"%NODE_EXE%" "%~dp0ui_server.js" --port 47121 --config "%~dp0config.json"
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
  echo.
  echo Agent Relay UI exited with code %EXIT_CODE%.
  pause
)
popd
exit /b %EXIT_CODE%
