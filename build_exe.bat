@echo off
rem Сборка ShowControl.exe (один файл, без консоли). Запускать из папки проекта.
cd /d "%~dp0"
py -3 -m pip install -r requirements.txt pyinstaller || goto :err
py -3 make_icon.py || goto :err
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name ShowControl --icon app.ico ^
  --paths app ^
  --add-data "static;static" ^
  --collect-all sounddevice --collect-all soundfile ^
  --hidden-import pystray._win32 ^
  server.py || goto :err
echo.
echo Готово: dist\ShowControl.exe
echo Если нужен ffmpeg (mp3/aac и т.п.), положите ffmpeg.exe рядом с ShowControl.exe.
pause
exit /b 0
:err
echo.
echo Сборка не удалась.
pause
exit /b 1
