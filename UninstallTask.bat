@echo off
schtasks /Delete /TN "BaiduNetdiskAutoTasks" /F
echo Scheduled task removed.
pause
