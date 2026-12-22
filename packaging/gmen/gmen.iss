; gmen's Windows installer (Inno Setup): per user, no admin needed.
#ifndef AppVersion
  #define AppVersion "0.0"
#endif

[Setup]
AppId={{ECE61DE5-DD58-4AEA-AC80-09EFF3A1DC45}
AppName=gmen
AppVersion={#AppVersion}
AppPublisher=Wallisoft
AppPublisherURL=https://gmen.vml.onl
DefaultDirName={localappdata}\Programs\Gmen
DefaultGroupName=Gmen
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=Gmen-Setup
SetupIconFile=..\..\build\gmen.ico
UninstallDisplayIcon={app}\Gmen.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Files]
Source: "..\..\build\gmen.dist\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\Gmen"; Filename: "{app}\Gmen.exe"
Name: "{userdesktop}\Gmen"; Filename: "{app}\Gmen.exe"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "A gmen icon on the desktop"; Flags: unchecked

[Run]
Filename: "{app}\Gmen.exe"; Description: "Start gmen now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{cmd}"; Parameters: "/c taskkill /im Gmen.exe /f"; Flags: runhidden; RunOnceId: "StopGmen"

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
