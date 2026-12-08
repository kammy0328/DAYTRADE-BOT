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
; 64비트 Windows 10 이상 (프로그램이 64비트로 빌드됨)
ArchitecturesAllowed=x64
MinVersion=10.0
VersionInfoVersion={#MyAppVersion}
VersionInfoProductName={#MyAppName}
VersionInfoDescription={#MyAppName} 설치

[Languages]
#if FileExists(AddBackslash(CompilerPath) + "Languages\Korean.isl")
Name: "korean"; MessagesFile: "compiler:Languages\Korean.isl"
#else
Name: "english"; MessagesFile: "compiler:Default.isl"
#endif

[Tasks]
Name: "desktopicon"; Description: "바탕화면에 바로가기 만들기"; GroupDescription: "바로가기:"
Name: "autostart"; Description: "Windows를 켤 때 자동으로 실행 (암호를 입력하기 전에는 매매하지 않음)"; GroupDescription: "시작:"; Flags: unchecked

[Files]
Source: "..\dist\DaytradeBot\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[InstallDelete]
; 예전 버전의 프로그램 파일만 정리 (data\ 와 .env 는 건드리지 않음)
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExe}"; Tasks: desktopicon
; tools\autostart_on.bat 과 같은 이름을 써서 바로가기가 두 개 생기지 않게 한다
Name: "{userstartup}\DaytradeBot"; Filename: "{app}\{#MyAppExe}"; WorkingDir: "{app}"; Tasks: autostart

[Run]
; 직접 설치할 때만 마지막 화면에서 실행. 앱 안 업데이트(조용한 설치)는 업데이트 배치가 다시 켠다 (두 번 켜지지 않게)
Filename: "{app}\{#MyAppExe}"; Description: "단타봇 실행"; Flags: nowait postinstall skipifsilent

[Code]
{ 화면은 Microsoft Edge WebView2 런타임으로 그린다. Windows 11 에는 들어 있고 Windows 10 도 대부분 있지만,
  없는 PC 에서는 설치할 때 Microsoft 에서 내려받아 넣는다. (실패해도 프로그램은 기본 브라우저로 열린다) }
var
  DownloadPage: TDownloadWizardPage;

function WebView2Version(RootKey: Integer; SubKey: String): Boolean;
var
  V: String;
begin
  Result := RegQueryStringValue(RootKey, SubKey, 'pv', V) and (V <> '') and (V <> '0.0.0.0');
end;

function WebView2Installed: Boolean;
begin
  Result := WebView2Version(HKLM, 'SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')
    or WebView2Version(HKLM, 'SOFTWARE\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}')
    or WebView2Version(HKCU, 'Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}');
end;

procedure InitializeWizard;
begin
  DownloadPage := CreateDownloadPage('구성 요소 준비', 'Microsoft Edge WebView2 런타임을 내려받는 중입니다.', nil);
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  ResultCode: Integer;
begin
  Result := True;
  if WizardSilent then
    Exit;
  if (CurPageID = wpReady) and (not WebView2Installed) then
  begin
    DownloadPage.Clear;
    DownloadPage.Add('https://go.microsoft.com/fwlink/p/?LinkId=2124703', 'MicrosoftEdgeWebview2Setup.exe', '');
    DownloadPage.Show;
    try
      try
        DownloadPage.Download;
        Exec(ExpandConstant('{tmp}\MicrosoftEdgeWebview2Setup.exe'), '/silent /install', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
      except
        MsgBox('WebView2 런타임을 내려받지 못했습니다. 설치는 계속되며, 프로그램은 기본 브라우저로 열립니다.', mbInformation, MB_OK);
      end;
    finally
      DownloadPage.Hide;
    end;
  end;
end;

{ 제거할 때: 매매 기록·설정(암호화된 API 키)은 기본으로 남기고, 원하면 함께 지운다 }
procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataDir := ExpandConstant('{localappdata}\DaytradeBot');
    if DirExists(DataDir) and (not UninstallSilent) then
      if MsgBox('매매 기록과 설정(암호화된 API 키 포함)도 지울까요?' + #13#10 + '다시 설치해서 계속 쓸 계획이면 "아니요"를 누르세요.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
        DelTree(DataDir, True, True, True);
  end;
end;
