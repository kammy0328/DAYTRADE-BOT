@echo off
chcp 65001 > nul
REM 단타봇 Windows exe 빌드 (PyInstaller, onedir)
cd /d %~dp0\..
python -m pip install -r requirements.txt pyinstaller || exit /b 1
python -m pytest -q || (echo 테스트 실패로 빌드를 중단합니다 & exit /b 1)
pyinstaller --noconfirm --clean --windowed --name DaytradeBot ^
  --add-data "ui\static;ui\static" ^
  --icon assets\icon.ico --collect-submodules webview --collect-data tzdata ^
  --distpath dist --workpath build\out main.py || exit /b 1
if not exist dist\DaytradeBot\.env.example copy .env.example dist\DaytradeBot\.env.example > nul
echo.
echo 완료: dist\DaytradeBot\DaytradeBot.exe
echo dist\DaytradeBot 폴더에 .env 를 만들고 실행하세요.
