@echo off
setlocal
set "SIGNAL_PROJECT=%~dp0.."
if not exist "%SIGNAL_PROJECT%\.venv\Scripts\python.exe" (
  echo Project Python was not found. Run the normal project setup first.
  exit /b 2
)
"%SIGNAL_PROJECT%\.venv\Scripts\python.exe" -m signal_bot.windows_task --project-root "%SIGNAL_PROJECT%" %*
exit /b %errorlevel%
