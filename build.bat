@echo off
cd /d "%~dp0"
py -m pip install pyinstaller
py -m PyInstaller --onefile --name MattAIStudio --add-data "index.html;." server.py
echo.
echo Готово: dist\MattAIStudio.exe
pause
