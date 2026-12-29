@echo off
setlocal
cd /d "%~dp0"
py -3 -m pip install --upgrade pip
py -3 -m pip install -r requirements.txt pyinstaller
if errorlevel 1 goto :error
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name SortMate --collect-all PySide6 --collect-all keyring --collect-submodules pypdf --collect-submodules docx --collect-submodules openpyxl --collect-submodules pptx main.py
if errorlevel 1 goto :error
echo.
echo Готово: dist\SortMate.exe
pause
goto :eof
:error
echo Ошибка сборки. Проверь Python и сообщения выше.
pause
