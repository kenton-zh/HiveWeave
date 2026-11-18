@echo off
REM ============================================================
REM  HiveWeave Full Stack Startup Script (silent mode)
REM  Starts both backend (port 4000) and frontend (port 5173) in HIDDEN
REM  windows - no popup, no console flicker.
REM
REM  Usage: start-all.bat
REM    Backend:  http://localhost:4000
REM              json log  : tasks\backend-YYYYMMDD-HHMMSS.output
REM              stdio log : tasks\backend-YYYYMMDD-HHMMSS.console.log
REM    Frontend: http://localhost:5173  log: tasks\frontend-YYYYMMDD-HHMMSS.log
REM
REM  Stop:   stop.bat   (port-based kill + in-flight startup fallback)
REM
REM  The visible-mode .bat files (start-backend.bat / start-frontend.bat)
REM  are unchanged - run them directly from an IDE terminal to watch the
REM  live stream of uvicorn / Vite output.
REM
REM  NOTE (2026-11-18): keep EVERY line of this file ASCII-only. A .bat with
REM  UTF-8 Chinese comments is parsed byte-wise under the OEM codepage (936),
REM  a multi-byte comment can swallow the CRLF or the leading "REM", and the
REM  next physical line then runs as a command (observed: mojibake errors and
REM  a dropped frontend launch). Rationale lives in the Python sources.
REM ============================================================

REM --- Kill stale services (port-based) ---
echo [HiveWeave] Stopping any stale services on 4000 / 5173...
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":4000 " ^| findstr "LISTENING"') do (
    echo   killing backend PID %%a
    taskkill /F /PID %%a >nul 2>&1
)
for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":5173 " ^| findstr "LISTENING"') do (
    echo   killing frontend PID %%a
    taskkill /F /PID %%a >nul 2>&1
)
timeout /t 2 /nobreak >nul

REM --- Prepare log directory ---
if not exist "%~dp0tasks" mkdir "%~dp0tasks"
for /f %%i in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set TS=%%i
set "BACKEND_LOG=%~dp0tasks\backend-%TS%.output"
set "BACKEND_CONSOLE=%~dp0tasks\backend-%TS%.console.log"
set "FRONTEND_LOG=%~dp0tasks\frontend-%TS%.log"

REM --- Build the hidden backend command line as ONE variable ---
REM Build then pass as a single quoted arg to wscript - keeps BAT's
REM &/&&/pipe parsing out of the picture. Path is fully expanded so
REM cmd /c inside the hidden window doesn't depend on cwd.
REM
REM stdio must be captured (2026-11-18): in the hidden window uvicorn's
REM "Started server process" / "Application startup complete" / traceback
REM only go to stdio. Without a file they are invisible - the last line of
REM the json log then looks like a normal startup line with no error, which
REM is exactly how "the backend did not start" was misdiagnosed. The json
REM log is written by the platform FileHandler into a different file, so
REM there is no duplication.
set "BE_CMD=cmd /c set PYTHONUNBUFFERED=1&& set HIVEWEAVE_LOG_JSON=1&& set HIVEWEAVE_LOG_LEVEL=INFO&& set HIVEWEAVE_LOG_FILE=%BACKEND_LOG%&& cd /d %~dp0apps\hiveweave-py&& .venv\Scripts\python.exe -u -m uvicorn hiveweave.main:app --host 127.0.0.1 --port 4000 --workers 1 --limit-concurrency 100 --backlog 2048 --timeout-keep-alive 30 1>> "%BACKEND_CONSOLE%" 2>&1"

REM --- Launch backend silently ---
echo [HiveWeave] Starting backend silently  ^> %BACKEND_CONSOLE%
wscript.exe //nologo "%~dp0silent-run.vbs" "%BE_CMD%"

REM --- Wait for backend to bind 4000 ---
REM The old code slept 8s and did ONE netstat, then printed a WARNING - that
REM was a structural false negative: measured on this box, imports alone take
REM ~14s and the startup sweeps another ~100s, so a healthy start always
REM exceeded 8s. netstat polling is not used (the host stdin pipe makes it
REM report "Input redirection is not supported"); a single TcpClient probe
REM loop inside ONE powershell process is used instead.
echo [HiveWeave] Waiting for backend to bind 4000 (up to 600s)...
call :wait_port 4000 600
if errorlevel 1 (
    echo [HiveWeave] WARNING: backend did not bind 4000 within 600s - check:
    echo   %BACKEND_CONSOLE%
    echo   %BACKEND_LOG%
) else (
    echo [HiveWeave] Backend is up.
)

REM --- Prepend Node 22 to PATH (system has Node 24 globally; HiveWeave needs 22) ---
set "NODE22=%LOCALAPPDATA%\Programs\node-v22.20.0-win-x64"
if exist "%NODE22%\node.exe" set "PATH=%NODE22%;%PATH%"

REM --- Build the hidden frontend command line as ONE variable ---
set "FE_CMD=cmd /c cd /d %~dp0apps\web&& npm run dev 1> "%FRONTEND_LOG%" 2>&1"

echo [HiveWeave] Starting frontend silently ^> %FRONTEND_LOG%
wscript.exe //nologo "%~dp0silent-run.vbs" "%FE_CMD%"

REM --- Wait for frontend to bind 5173 ---
echo [HiveWeave] Waiting for frontend to bind 5173 (up to 120s)...
call :wait_port 5173 120
if errorlevel 1 (
    echo [HiveWeave] WARNING: frontend did not bind 5173 within 120s - check %FRONTEND_LOG%
) else (
    echo [HiveWeave] Frontend is up.
)

echo.
echo [HiveWeave] Both services running silently:
echo   Backend:  http://localhost:4000  log: %BACKEND_LOG%
echo             console: %BACKEND_CONSOLE%
echo   Frontend: http://localhost:5173  log: %FRONTEND_LOG%
echo.
echo   stop.bat   - kill both services
echo   tail -f    - watch logs in another terminal
exit /b 0

REM --- :wait_port <port> <timeout_s> ---
REM One powershell process polls internally (no per-iteration spawn):
REM exit 0 when the port accepts a connection, exit 1 on timeout.
:wait_port
powershell -NoProfile -Command "$end=(Get-Date).AddSeconds(%~2); while((Get-Date) -lt $end){ $c=New-Object Net.Sockets.TcpClient; try{ $c.Connect('127.0.0.1', %~1); exit 0 } catch { Start-Sleep -Milliseconds 700 } finally { $c.Dispose() } }; exit 1"
exit /b %errorlevel%
