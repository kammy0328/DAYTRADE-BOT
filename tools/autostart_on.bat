@echo off
chcp 65001 > nul
REM Windows 로그인 시 단타봇을 자동 실행 (시작프로그램 폴더에 바로가기 생성)
REM 시작 암호는 PC 앞에서 직접 입력해야 합니다. 그 전까지는 매매하지 않습니다.
set "EXE=%~dp0..\DaytradeBot.exe"
if not exist "%EXE%" set "EXE=%~dp0..\dist\DaytradeBot\DaytradeBot.exe"
if not exist "%EXE%" (echo DaytradeBot.exe 를 찾지 못했습니다 & exit /b 1)
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Startup')+'\DaytradeBot.lnk'); $s.TargetPath=(Resolve-Path '%EXE%').Path; $s.WorkingDirectory=Split-Path $s.TargetPath; $s.Save()"
echo 자동 실행을 켰습니다.
