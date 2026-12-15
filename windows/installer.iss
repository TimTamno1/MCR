; MRC+ installer (Inno Setup). Built by release.ps1. Per-user install: no admin, and the app can update itself.
#ifndef AppVersion
  #define AppVersion "1.0.0"
#endif
[Setup]
AppId={{8E2F4C1A-6B7D-4E3F-9A2B-MRCPLUS00001}
AppName=MRC+
AppVersion={#AppVersion}
AppPublisher=MRC+
AppPublisherURL=https://github.com/TimTamno1/MCR
DefaultDirName={localappdata}\Programs\MRC+
DefaultGroupName=MRC+
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=dist
OutputBaseFilename=MRC+ Setup

UninstallDisplayIcon={app}\MRC+.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Shortcuts:"

[Files]
Source: "dist\MRC+\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\MRC+"; Filename: "{app}\MRC+.exe"
Name: "{group}\Uninstall MRC+"; Filename: "{uninstallexe}"
Name: "{autodesktop}\MRC+"; Filename: "{app}\MRC+.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\MRC+.exe"; Description: "Start MRC+"; Flags: nowait postinstall skipifsilent
