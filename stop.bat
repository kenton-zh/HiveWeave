@echo off
REM ============================================================
REM  HiveWeave Service Stopper
REM  Usage: stop.bat
REM  Kills any process LISTENING on 4000 (backend) and 5173 (frontend).
REM  Port-based kill is reliable across npm/cmd/node wrapping layers.
REM  Does NOT kill all node.exe (that would also kill project game servers
REM  started via start_dev_server).
REM
REM  ASCII-ONLY FILE (see start-all.bat header): a UTF-8 comment under the
REM  OEM codepage can swallow the CRLF / the leading "REM" and the next line
REM  then runs as a command.
REM ============================================================

echo [HiveWeave] Stopping services on ports 4000 (backend) and 5173 (frontend)...

set "FOUND=0"

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":4000 " ^| findstr "LISTENING"') do (
    echo   killing backend PID %%a
    taskkill /F /PID %%a >nul 2>&1
    set "FOUND=1"
)

for /f "tokens=5" %%a in ('netstat -ano ^| findstr ":5173 " ^| findstr "LISTENING"') do (
    echo   killing frontend PID %%a
    taskkill /F /PID %%a >nul 2>&1
    set "FOUND=1"
)

REM --- in-flight startup fallback (2026-11-18) ---
REM The port loops only reach processes that already LISTEN. During startup the
REM backend is NOT listening on 4000 (it is still inside lifespan), so the loops
REM above cannot touch it - measured: only a manual taskkill worked. Sweep by
REM command line instead, which covers the interpreter and its cmd wrapper.
REM -ne $PID is mandatory: this very powershell process carries the same literal
REM pattern in its own command line and would otherwise kill itself mid-sweep.
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*hiveweave.main:app*' } | ForEach-Object { try { Stop-Process -Id $_.ProcessId -Force -ErrorAction Stop; Write-Host ('  killing in-flight PID ' + $_.ProcessId) } catch {} }"

if "%FOUND%"=="0" echo   no listener on 4000/5173 (the cmdline sweep above may still have stopped an in-flight backend).
echo [HiveWeave] Done.
