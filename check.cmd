@echo off
rem Runs every test. Use it after any change and before building an installer.
rem   check.cmd          everything (about half a minute; makes test videos and renders a few Shorts)
rem   check.cmd quick    skips the render
cd /d "%~dp0"
set FAILED=0
.venv\Scripts\python.exe tests\test_logic.py || set FAILED=1
if /i "%~1"=="quick" (
  .venv\Scripts\python.exe tests\test_app.py QuickParts QuickPremiereExport QuickSpeakers QuickAnimatedCaptions QuickPublish QuickServer || set FAILED=1
  .venv\Scripts\python.exe tests\test_music.py QuickListening QuickSuggestions QuickSettings || set FAILED=1
  .venv\Scripts\python.exe tests\test_autorun.py QuickStale QuickPeer QuickPages QuickPremiere || set FAILED=1
  .venv\Scripts\python.exe tests\test_sound.py Quick || set FAILED=1
  .venv\Scripts\python.exe tests\test_premiere2020.py Quick || set FAILED=1
) else (
  .venv\Scripts\python.exe tests\test_app.py || set FAILED=1
  .venv\Scripts\python.exe tests\test_music.py || set FAILED=1
  .venv\Scripts\python.exe tests\test_autorun.py || set FAILED=1
  .venv\Scripts\python.exe tests\test_sound.py || set FAILED=1
  .venv\Scripts\python.exe tests\test_premiere2020.py || set FAILED=1
)
echo.
if "%FAILED%"=="1" (
  echo SOMETHING FAILED - read the lines above.
  exit /b 1
)
echo ALL GOOD
