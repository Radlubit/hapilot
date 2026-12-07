#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif

[Setup]
AppId={{E8A3C5D1-7F42-4B9E-A163-2C8D5F0B9E44}
AppName=HAPilot Client
AppVersion={#AppVersion}
AppPublisher=Radlubit
AppPublisherURL=https://github.com/Radlubit/hapilot
AppSupportURL=https://github.com/Radlubit/hapilot/issues
DefaultDirName={autopf}\HAPilot
DefaultGroupName=HAPilot
OutputDir={#RepoRoot}\release
OutputBaseFilename=HAPilot-Client-Setup-{#AppVersion}
Compression=lzma2
SolidCompression=yes
PrivilegesRequired=lowest
CloseApplications=yes
RestartApplications=no

[Files]
Source: "{#RepoRoot}\dist\win\HAPilot\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs

[Icons]
Name: "{group}\HAPilot"; Filename: "{app}\HAPilot.exe"; Parameters: "--toggle"; AppUserModelID: "Radlubit.HAPilot"
Name: "{autodesktop}\HAPilot"; Filename: "{app}\HAPilot.exe"; Parameters: "--toggle"; AppUserModelID: "Radlubit.HAPilot"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Создать ярлык на рабочем столе"; Flags: unchecked
Name: "autostart"; Description: "Запускать вместе с Windows"; Flags: checkedonce

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "HAPilot"; ValueData: """{app}\HAPilot.exe"""; Tasks: autostart

[Run]
Filename: "{app}\HAPilot.exe"; Parameters: "--show"; Description: "Запустить HAPilot"; Flags: nowait postinstall skipifsilent
