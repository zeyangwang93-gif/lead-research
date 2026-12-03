@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo 项目虚拟环境缺失，请先安装项目依赖。
  goto :failed
)
call ".venv\Scripts\activate.bat"
if errorlevel 1 goto :failed
python -c "import streamlit" >nul 2>&1
if errorlevel 1 (
  echo 缺少 Streamlit。请由安装人员运行 .venv\Scripts\python.exe -m pip install -r requirements.txt
  goto :failed
)
python -X utf8 launch_web_ui.py %*
if errorlevel 1 goto :failed
exit /b 0
:failed
echo 启动失败。请查看上方提示。
pause
exit /b 1
