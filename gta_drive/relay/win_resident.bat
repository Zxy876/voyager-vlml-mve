@echo off
REM MVE-GTA 常驻入口：拉起「隧道保活」与「转发器」两个最小化窗口。
REM 转发器自带断流自愈（30s 无帧自动重连）；隧道由 win_tunnel_loop.bat 保活。
REM 路径按实际仓库位置改（默认 C:\gta\repo）。
set REPO=C:\gta\repo

start "mve-gta-tunnel" /min cmd /c "%REPO%\gta_drive\relay\win_tunnel_loop.bat"
timeout /t 2 /nobreak >nul
start "mve-gta-forwarder" /min cmd /c "py %REPO%\gta_drive\relay\win_forwarder.py --relay 127.0.0.1:9778"
echo.
echo 两个常驻窗口已拉起（最小化在任务栏）：
echo   mve-gta-tunnel     SSH 隧道保活 19778 -^> VPS:9778
echo   mve-gta-forwarder  游戏桥 9777 -^> 隧道
echo 关闭对应窗口即停止该环节。
