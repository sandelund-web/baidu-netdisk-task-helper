@echo off
REM 立即手动执行一次（自动寻找 PATH 里的 pythonw；找不到请把 pythonw.exe 完整路径写进 start "" 后面）
chcp 65001 >nul
cd /d "%~dp0"
start "" pythonw "%~dp0scheduled_run.py" --force
