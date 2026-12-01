@echo off
rem ddBot 一键启动(使用项目自带的虚拟环境,不依赖全局 Python)
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo [!] 未找到虚拟环境,请先运行: python -m venv .venv ^&^& .venv\Scripts\pip install -r requirements.txt
    pause
    exit /b 1
)
".venv\Scripts\python.exe" main.py
pause
