@echo off
chcp 65001 > nul
del "%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\DaytradeBot.lnk" 2> nul
echo 자동 실행을 껐습니다.
