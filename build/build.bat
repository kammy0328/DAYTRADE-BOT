@echo off
chcp 65001 > nul
REM 단타봇 Windows exe 빌드 (PyInstaller, onedir)
cd /d %~dp0\..
python -m pip install -r requirements.txt "pyinstaller>=6.10,<7" || exit /b 1
python -m pytest -q || (echo 테스트 실패로 빌드를 중단합니다 & exit /b 1)
REM python -m PyInstaller 로 부른다 (pyinstaller 명령은 --collect-submodules 가 우리 패키지를 찾지 못한다. .github\workflows\release.yml 참고)
python -m PyInstaller --noconfirm --clean --windowed --name DaytradeBot ^
  --add-data "ui\static;ui\static" --add-data ".env.example;." ^
  --icon assets\icon.ico --collect-submodules webview --collect-submodules pystray --hidden-import PIL.Image --collect-data tzdata ^
  --collect-submodules backtest --collect-submodules broker --collect-submodules coin --collect-submodules config ^
  --collect-submodules core --collect-submodules execution --collect-submodules intel --collect-submodules market_data ^
  --collect-submodules notify --collect-submodules storage --collect-submodules strategy --collect-submodules ui ^
  --distpath dist --workpath build\out main.py || exit /b 1
python tools\bundle_check.py dist\DaytradeBot\DaytradeBot.exe --static dist\DaytradeBot\_internal\ui\static || (echo 빌드에 빠진 파일이 있습니다 & exit /b 1)
if not exist dist\DaytradeBot\.env.example copy .env.example dist\DaytradeBot\.env.example > nul
echo.
echo 완료: dist\DaytradeBot\DaytradeBot.exe
echo dist\DaytradeBot 폴더에 .env 를 만들고 실행하세요.
