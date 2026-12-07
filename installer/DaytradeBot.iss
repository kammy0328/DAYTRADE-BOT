; 단타봇 설치 파일 (Inno Setup 6). CI 가 APP_VERSION 환경변수로 버전을 넣는다.
#define MyAppName "단타봇"
#define MyAppExe "DaytradeBot.exe"
#define MyAppVersion GetEnv("APP_VERSION")
#if MyAppVersion == ""
  #define MyAppVersion "0.0.0"
#endif

[Setup]
AppId={{6F3C2B1E-7A44-4C1D-9E2B-5D8A1F0C9B37}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher=kammy0328
AppPublisherURL=https://github.com/kammy0328/DAYTRADE-BOT
; 관리자 권한 없이 사용자 폴더에 설치 (데이터·설정도 같은 폴더의 data\ 에 저장, 업데이트해도 유지)
PrivilegesRequired=lowest
DefaultDirName={localappdata}\Programs\DaytradeBot
DisableProgramGroupPage=yes
DisableDirPage=auto
OutputDir=..\dist_installer
OutputBaseFilename=DaytradeBot-Setup
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=force
RestartApplications=no
UninstallDisplayIcon={app}\{#MyAppExe}
SetupIconFile=..\assets\icon.ico
UninstallDisplayName={#MyAppName}

[Languages]
#if FileExists(AddBackslash(CompilerPath) + "Languages\Korean.isl")
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
#else
Name: "english"; MessagesFile: "compiler:Default.isl"
#endif

[Tasks]
Name: "desktopicon"; Description: "바탕화면에 바로가기 만들기"; GroupDescription: "바로가기:"

[Files]
Source: "..\dist\DaytradeBot\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; 예전 버전의 프로그램 파일만 정리 (data\ 와 .env 는 건드리지 않음)
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon

[Run]
; 직접 설치할 때만 마지막 화면에서 실행. 앱 안 업데이트(조용한 설치)는 업데이트 배치가 다시 켠다 (두 번 켜지지 않게)
Filename: "{app}\{#MyAppExe}"; Description: "단타봇 실행"; Flags: nowait postinstall skipifsilent
