@echo off
rem ===========================================================================
rem  model-start.bat  --  EXAMPLE only: start a local llama-server (Qwen3VL).
rem  The app never calls this script. Skipping it is fine with a remote API.
rem
rem  Same defaults as model-start.sh. Override before running, e.g.
rem      set PIC_PORT=8190 ^&^& model-start.bat
rem      set PIC_MODEL=D:\other\model.gguf ^&^& model-start.bat
rem
rem  Kept ASCII-only on purpose; see the note in start.bat.
rem ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"
title llama-server  (Qwen3VL-8B)

if not defined PIC_MODEL  set "PIC_MODEL=D:\LLMModels\model\Qwen3VL-8B-Instruct-Q4_K_M.gguf"
if not defined PIC_MMPROJ set "PIC_MMPROJ=D:\LLMModels\mmproj\mmproj-Qwen3VL-8B-Instruct-F16.gguf"
if not defined PIC_HOST   set "PIC_HOST=0.0.0.0"
if not defined PIC_PORT   set "PIC_PORT=8186"
if not defined PIC_CTX    set "PIC_CTX=60000"
if not defined PIC_GPU    set "PIC_GPU=32"
if not defined PIC_THREADS set "PIC_THREADS=8"

where llama-server >nul 2>&1
if errorlevel 1 goto nobin
if not exist "%PIC_MODEL%" goto nomodel
if not exist "%PIC_MMPROJ%" goto nommproj

echo.
echo   model  : %PIC_MODEL%
echo   mmproj : %PIC_MMPROJ%
echo   endpoint: http://127.0.0.1:%PIC_PORT%/v1/chat/completions
echo   Close this window to stop the server.
echo.

llama-server -m "%PIC_MODEL%" --mmproj "%PIC_MMPROJ%" ^
    --host %PIC_HOST% --port %PIC_PORT% ^
    --gpu-layers %PIC_GPU% -c %PIC_CTX% -t %PIC_THREADS% --temp 0.1 ^
    --cache-type-k q4_0 --cache-type-v q4_0 --flash-attn on

set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto done
echo.
echo   [x] llama-server exited with code %RC%. Read the lines above.
pause >nul

:done
endlocal & exit /b %RC%

:nobin
echo.
echo   [x] "llama-server" is not on PATH.
echo       Add the llama.cpp bin folder to PATH, or edit PIC_MODEL/PIC_MMPROJ
echo       at the top of this file to point at your own build.
echo.
pause >nul
endlocal
exit /b 127

:nomodel
echo.
echo   [x] Model file not found:
echo       %PIC_MODEL%
echo.
pause >nul
endlocal
exit /b 2

:nommproj
echo.
echo   [x] mmproj file not found:
echo       %PIC_MMPROJ%
echo.
pause >nul
endlocal
exit /b 2
