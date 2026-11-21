@echo off
REM MVE-GTA SSH 隧道保活循环：断了 10 秒后自动重连。
REM ServerAliveInterval 让半开连接快速暴露；ExitOnForwardFailure 让
REM 转发失败（VPS 侧 9778 没监听等）直接退出走重连，不死挂。
set SSH_ALIAS=mve-vps
set LOCAL_PORT=19778
set REMOTE_TARGET=127.0.0.1:9778

:loop
echo [%date% %time%] SSH tunnel starting (%LOCAL_PORT% -^> %REMOTE_TARGET%) ...
ssh -N ^
  -o ServerAliveInterval=15 ^
  -o ServerAliveCountMax=3 ^
  -o ExitOnForwardFailure=yes ^
  -o ConnectTimeout=10 ^
  -L %LOCAL_PORT%:%REMOTE_TARGET% %SSH_ALIAS%
echo [%date% %time%] tunnel exited, retrying in 10s ...
timeout /t 10 /nobreak >nul
goto loop
