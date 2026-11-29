@echo off
rem ===========================================================================
rem  Pic-AI-Workflow v2  --  launcher
rem
rem  Why this file exists:
rem  the old one-liner "uv run app.py" fell back to uv's own Python, which has
rem  no Pillow, so app.py died on import in under a second and the console
rem  window closed before anything could be read. On a plain Windows box it is
rem  worse: "python" resolves to the Microsoft Store stub and "py" may not
rem  exist at all, so no interpreter with Pillow can be found.
rem
rem  What this does:
rem    1. cds to its own folder, so double-clicking from anywhere works
rem    2. looks for a Python that really can "import PIL", in this order:
rem         .venv  >  python  >  py -3
rem    3. if there is none, builds .venv here with uv (network, first run only)
rem    4. runs app.py, passing arguments through:  start.bat --port 8300
rem    5. keeps the window open whenever something fails
rem
rem  This file is deliberately ASCII-only: cmd.exe reads .bat with the OEM code
rem  page, so UTF-8 Chinese turns into mojibake. Chinese output comes from
rem  app.py, which handles its own console encoding.
rem ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"
title Pic-AI-Workflow v2

set "PY="
set "PYARG="

rem ---- 1. project virtual env ----------------------------------------------
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -c "import PIL" >nul 2>&1
    if not errorlevel 1 set PY="%~dp0.venv\Scripts\python.exe"
)
if defined PY goto run

rem ---- 2. python on PATH (the Store stub fails this import, so it is safe) --
python -c "import PIL" >nul 2>&1
if not errorlevel 1 (
    set PY=python
    goto run
)

rem ---- 3. the py launcher --------------------------------------------------
py -3 -c "import PIL" >nul 2>&1
if not errorlevel 1 (
    set PY=py
    set "PYARG=-3"
    goto run
)

rem ---- 4. nothing usable yet: build .venv with uv -------------------------
where uv >nul 2>&1
if errorlevel 1 goto missing

echo.
echo   [i] No Python with Pillow found here yet.
echo       Creating .venv in this folder (first run only, needs network)...
echo.
if exist "%~dp0.venv\Scripts\python.exe" goto uvinstall
uv venv .venv
if errorlevel 1 goto bootfail

:uvinstall
uv pip install --python "%~dp0.venv\Scripts\python.exe" -r requirements.txt
if errorlevel 1 goto bootfail
"%~dp0.venv\Scripts\python.exe" -c "import PIL" >nul 2>&1
if errorlevel 1 goto bootfail
set PY="%~dp0.venv\Scripts\python.exe"
goto run

:bootfail
echo.
echo  ---------------------------------------------------------------
echo   [x] Could not prepare .venv automatically.
echo       Run these two lines by hand, then start me again:
echo           uv venv .venv
echo           uv pip install --python .venv\Scripts\python.exe -r requirements.txt
echo  ---------------------------------------------------------------
echo.
pause >nul
endlocal
exit /b 9009

:missing
echo.
echo  ---------------------------------------------------------------
echo   [x] No Python that can "import PIL", and no uv to build one.
echo       Tried: .venv\Scripts\python.exe, python, py -3, uv
echo  ---------------------------------------------------------------
echo.
echo   Either install Python 3.10+ from https://www.python.org/downloads/
echo   and TICK "Add python.exe to PATH", or install uv:
echo       winget install --id=astral-sh.uv -e
echo.
echo   Then run this file again.
echo.
pause >nul
endlocal
exit /b 9009

:run
echo.
echo   Python : %PY% %PYARG%
echo   Folder : %CD%
echo   Close this window, or press Ctrl+C, to stop the server.
echo.
%PY% %PYARG% app.py %*

set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto done

echo.
echo  ---------------------------------------------------------------
echo   [x] app.py exited with code %RC%. The reason is in the lines above.
echo  ---------------------------------------------------------------
echo.
echo   Window stays open so you can read it. Press any key to close.
pause >nul

:done
endlocal & exit /b %RC%
