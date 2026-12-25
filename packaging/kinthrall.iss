; Kinthrall — Windows Installer Script (Inno Setup 6)
; Builds Kinthrall_Setup.exe from dist\Kinthrall\*

#ifndef AppVersion
  #define AppVersion "0.4.11"
#endif

[Setup]
AppId={{8F9C2B3D-4E7A-4D21-9A63-5C1F7B82E409}
AppName=Kinthrall — Kindroid Bridge for Conan Exiles
AppVersion={#AppVersion}
AppPublisher=Goorooj
AppPublisherURL=https://github.com/goorooj/Kinthrall
AppSupportURL=https://github.com/goorooj/Kinthrall/issues
DefaultDirName={localappdata}\Kinthrall
DefaultGroupName=Kinthrall
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=output
OutputBaseFilename=Kinthrall_Setup
SetupIconFile=kinthrall.ico
UninstallDisplayIcon={app}\Kinthrall.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"
Name: "german"; MessagesFile: "compiler:Languages\German.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "Start Kinthrall automatically when Windows starts (auto-starts bridge)"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "..\dist\Kinthrall\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "..\LICENSE"; DestDir: "{app}"; Flags: ignoreversion
Source: "..\STEAM_MANUAL.txt"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\Kinthrall Bridge"; Filename: "{app}\Kinthrall.exe"
Name: "{group}\Kinthrall Bridge (Headless Server Mode)"; Filename: "{app}\Kinthrall.exe"; Parameters: "--headless"
Name: "{group}\Open Kinthrall Data Folder"; Filename: "{userappdata}\Kinthrall"
Name: "{group}\Uninstall Kinthrall"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Kinthrall Bridge"; Filename: "{app}\Kinthrall.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "KinthrallBridge"; ValueData: """{app}\Kinthrall.exe"" --autostart"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\Kinthrall.exe"; Description: "Launch Kinthrall Bridge now"; Flags: nowait postinstall skipifsilent
