@echo off
rem Builds dist\TgSaver.exe. Needs Python 3.12 from python.org (tick "Add to PATH").
py -3.12 -m venv .venv || python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\pyinstaller --noconfirm --onefile --windowed --name TgSaver --collect-data sv_ttk main.py
echo.
echo Done: dist\TgSaver.exe
pause
