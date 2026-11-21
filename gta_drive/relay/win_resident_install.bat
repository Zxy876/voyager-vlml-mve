@echo off
REM 一次性安装：注册「登录自启」计划任务并立即运行一次。
REM 之后每次开机登录，隧道+转发器自动拉起，不再需要手动开窗口。
REM 路径按实际仓库位置改（默认 C:\gta\repo）。
set REPO=C:\gta\repo

schtasks /create /f /tn "mve-gta-resident" ^
  /tr "\"%REPO%\gta_drive\relay\win_resident.bat\"" ^
  /sc onlogon /rl limited /f
if errorlevel 1 (
  echo 计划任务创建失败，检查是否用管理员身份运行。
  pause
  exit /b 1
)
schtasks /run /tn "mve-gta-resident"
echo.
echo 已安装并立即启动。验证：
echo   schtasks /query /tn mve-gta-resident
echo   netstat -ano ^| findstr "9777 19778"
echo （9777 LISTENING = 游戏内插件活着；19778 ESTABLISHED = 隧道通）
pause
