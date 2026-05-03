@echo off
cd /d %~dp0
set "PATH=F:\Program Files (x86);F:\Program Files (x86)\DLLs;%PATH%"
python -m streamlit run app.py
pause
