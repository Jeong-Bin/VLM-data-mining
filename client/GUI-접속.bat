@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
title edge-case GUI

rem ===========================================================
rem  edge-case mining GUI - one-click connect (Windows)
rem
rem  What it does:
rem    1) SSH to the server, check gui_server.py is running, start it if not
rem    2) Open a tunnel: local 8000 -> server 127.0.0.1:8000
rem    3) Open the browser
rem
rem  Closing this window closes the tunnel. The GUI process on the server
rem  keeps running (several people can share it, each with their own tunnel).
rem
rem  If the server changes, edit SERVER / SSH_PORT / REMOTE_DIR below.
rem
rem  !! KEEP THIS FILE ASCII-ONLY - no Korean, not even in rem lines. !!
rem  Under chcp 65001, cmd.exe miscounts the bytes of lines that contain
rem  multi-byte UTF-8 characters and re-runs the tail of such a line as a
rem  new command ("'000' is not recognized ..."). It depends on byte
rem  positions, so adding one Korean line anywhere can break the whole file.
rem  chcp 65001 itself stays, so Korean output from the server displays.
rem ===========================================================

set "USER=etri"
set "SERVER=10.254.82.152"
set "REMOTE_DIR=/home/etri/workplace/VLM-data-mining"
rem 10.254.82.152 uses ssh port 22, 10.254.92.108 uses ssh port 1024.
set "SSH_PORT=22"
set "RPORT=8000"
set "LPORT=8000"
set "DATA=local"

rem  The client version lives in ONE place: the VERSION file next to this
rem  file. It is shown below and sent to the server, which warns when a
rem  newer client exists. Do not write the version anywhere else.
set "CLIENT_VERSION="
if exist "%~dp0VERSION" set /p CLIENT_VERSION=<"%~dp0VERSION"
if not defined CLIENT_VERSION set "CLIENT_VERSION=unknown"

rem --- override by args: <this.bat> <server IP> <local port> <ssh port> <server port> ---
rem  The 4th (server port) is for when port 8000 on the server is taken.
if not "%~1"=="" set "SERVER=%~1"
if not "%~2"=="" set "LPORT=%~2"
if not "%~3"=="" set "SSH_PORT=%~3"
if not "%~4"=="" set "RPORT=%~4"

echo.
echo   edge-case GUI client v%CLIENT_VERSION%
echo   Server : %USER%@%SERVER%  ^(ssh port %SSH_PORT%^)
echo.

rem --- is ssh available ---
where ssh >nul 2>nul
if errorlevel 1 (
  echo [ERROR] ssh not found.
  echo         Install "OpenSSH Client" in Windows Settings ^> Apps ^> Optional features.
  echo         ^(built in since Windows 10 1809^)
  pause
  exit /b 1
)

rem --- if the local port is taken, find a free one ---
rem  No backward goto loop: use a forward-only for loop.
set "FREEPORT="
set /a PEND=LPORT+50
for /l %%p in (%LPORT%,1,%PEND%) do (
  if not defined FREEPORT (
    netstat -ano | findstr /r /c:"LISTENING" | findstr /c:":%%p " >nul 2>nul
    if errorlevel 1 set "FREEPORT=%%p"
  )
)
if not defined FREEPORT (
  echo [ERROR] Local ports %LPORT% to %PEND% are all in use.
  pause
  exit /b 1
)
if not "%FREEPORT%"=="%LPORT%" (
  echo [INFO] Local port %LPORT% is in use -^> using %FREEPORT%.
  set "LPORT=%FREEPORT%"
)

echo [1/3] Checking / starting the GUI on the server...
rem  Diagnosis is done by client/gui-doctor.sh on the server. An inline
rem  pgrep check used to live here, but its pattern also matched the ssh
rem  command itself, so it reported "already running" even when the GUI was
rem  dead, and nested quotes in batch broke it easily. One remote script
rem  call instead. The result comes back as a STATUS= line.
set "GUISTATUS="
rem  Inside for /f ( ... ) cmd turns an unquoted "=" into a space, so
rem  "-o ConnectTimeout=10" reached ssh as "-o ConnectTimeout 10" and ssh
rem  failed with "missing time value". Pass the option quoted, no "=".
for /f "usebackq tokens=* delims=" %%L in (`ssh -p %SSH_PORT% -o "ConnectTimeout 10" %USER%@%SERVER% "bash %REMOTE_DIR%/client/gui-doctor.sh '%REMOTE_DIR%' '%RPORT%' '%DATA%' '%CLIENT_VERSION%' 2>&1"`) do (
  echo %%L | findstr /b /c:"STATUS=" >nul && (set "GUISTATUS=%%L") || (echo %%L)
)

if not defined GUISTATUS (
  echo.
  echo [ERROR] Could not connect to the server ^(%USER%@%SERVER% port %SSH_PORT%^).
  echo   Check:
  echo    1^) Are you on the VPN / internal network?
  echo    2^) Is the server up?           ping %SERVER%
  echo    3^) Is your SSH key registered?  ssh -p %SSH_PORT% %USER%@%SERVER%
  echo    4^) Is the folder right?        REMOTE_DIR=%REMOTE_DIR%
  echo.
  pause
  exit /b 1
)

if "%GUISTATUS%"=="STATUS=FAIL" (
  echo.
  echo [STOP] The GUI could not be started, so the browser will not open. See above.
  echo.
  pause
  exit /b 1
)

echo [2/3] Opening tunnel  ^(local %LPORT% -^> server %RPORT%^)...
rem  Without an SSH key (password login), the hidden tunnel below has nowhere
rem  to ask for the password and would hang forever. Check key login first;
rem  if it fails, open the tunnel in this window to take the password. The
rem  browser is opened by a separate watcher once the port is up.
ssh -p %SSH_PORT% -o BatchMode=yes -o ConnectTimeout=10 %USER%@%SERVER% exit >nul 2>nul
if errorlevel 1 goto pwtunnel
rem  The tunnel runs without a window. Starting it with "start" left an extra
rem  window that stayed after this batch ended and had to be closed by hand.
set "PIDFILE=%TEMP%\edge_gui_tunnel_%LPORT%.pid"
rem  When this window goes away the watcher kills ssh too, so closing with X
rem  leaves no tunnel behind. The ps1 finds this window's PID itself by
rem  walking up its parents - passing it from batch breaks on nested quotes.
if not exist "%~dp0gui-tunnel.ps1" (
  echo [ERROR] gui-tunnel.ps1 is missing. Put it in the same folder as this file.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0gui-tunnel.ps1" ^
  -SshPort %SSH_PORT% -LocalPort %LPORT% -RemotePort %RPORT% ^
  -Target %USER%@%SERVER% -PidFile "%PIDFILE%" >nul
if errorlevel 1 (
  echo [WARN] Could not start the watcher ^(PowerShell policy^). Using a plain window.
  echo        In this case closing the window with X may leave the tunnel running.
  start "edge-case GUI tunnel" /min ssh -p %SSH_PORT% -N ^
    -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 ^
    -L %LPORT%:127.0.0.1:%RPORT% %USER%@%SERVER%
)

rem wait a moment for the tunnel to come up
for /l %%i in (1,1,20) do (
  timeout /t 1 /nobreak >nul
  netstat -ano | findstr /c:"127.0.0.1:%LPORT% " | findstr /c:"LISTENING" >nul 2>nul
  if not errorlevel 1 goto ready
)
echo [WARN] Could not confirm the tunnel. Opening the browser anyway.

:ready
echo [3/3] Opening browser...
start "" http://127.0.0.1:%LPORT%

echo.
echo   ============================================
echo    Connected: http://127.0.0.1:%LPORT%
echo   ============================================
echo.
echo   Press any key in this window to close the tunnel and exit.
pause >nul

call :killold
echo [gui] Tunnel closed.
endlocal
exit /b 0

:pwtunnel
rem  Password login: run ssh in the foreground of this window. Closing the
rem  window or Ctrl+C ends the tunnel too, so no watcher is needed. A hidden
rem  PowerShell opens the browser once the local port is up (up to 3 min,
rem  including the time to type the password).
echo.
echo   No SSH key registered, so the password is asked once more.
echo   The browser opens after you enter it. ^(How to register a key: README.md^)
echo   Closing this window or Ctrl+C ends the tunnel.
echo.
start "" /min powershell -NoProfile -NonInteractive -WindowStyle Hidden -Command "for($i=0;$i -lt 180;$i++){Start-Sleep 1; try{$c=New-Object Net.Sockets.TcpClient('127.0.0.1',%LPORT%); $c.Close(); Start-Process 'http://127.0.0.1:%LPORT%'; break}catch{}}"
ssh -p %SSH_PORT% -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 ^
  -L %LPORT%:127.0.0.1:%RPORT% %USER%@%SERVER%
echo.
echo [gui] Tunnel closed.
pause
endlocal
exit /b 0

:killold
rem  Kill exactly the tunnel this batch started, by PID. Matching by
rem  WINDOWTITLE could also catch an ssh session the user opened separately.
rem  Even if this cleanup did not run (window closed with X), the next run
rem  cleans up the leftover tunnel here, so ssh processes do not pile up.
if exist "%PIDFILE%" (
  for /f "usebackq delims=" %%p in ("%PIDFILE%") do taskkill /pid %%p /t /f >nul 2>nul
  del "%PIDFILE%" >nul 2>nul
)
exit /b 0
