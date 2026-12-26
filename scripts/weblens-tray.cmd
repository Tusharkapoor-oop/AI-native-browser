@echo off
setlocal
rem Launch WebLens tray + live activity dashboard from a checkout or the installer venv.
set "HERE=%~dp0"
if exist "%HERE%..\.venv\Scripts\weblens.exe" (
  "%HERE%..\.venv\Scripts\weblens.exe" tray %*
  exit /b %ERRORLEVEL%
)
if exist "%LOCALAPPDATA%\WebLens\venv\Scripts\weblens.exe" (
  "%LOCALAPPDATA%\WebLens\venv\Scripts\weblens.exe" tray %*
  exit /b %ERRORLEVEL%
)
echo WebLens is not installed. Run scripts\install-windows.ps1 first.
exit /b 1
