; Inno Setup script for the Ferry Windows installer.
; Build: ISCC /DAppVersion=0.6.0 packaging\windows\ferry.iss   (after PyInstaller made dist\Ferry)
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6F3C2A51-7E0B-4C1F-9C8E-F3B5A1D2E7C4}
AppName=Ferry
AppVersion={#AppVersion}
AppPublisher=Quiet Byte
AppPublisherURL=https://github.com/quietbytehq/ferry
DefaultDirName={autopf}\Ferry
DefaultGroupName=Ferry
UninstallDisplayIcon={app}\Ferry.exe
OutputDir=..\..\dist
OutputBaseFilename=Ferry-{#AppVersion}-Setup
SetupIconFile=ferry.ico
LicenseFile=..\..\LICENSE
Compression=lzma2/max
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequiredOverridesAllowed=dialog
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Files]
Source: "..\..\dist\Ferry\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{group}\Ferry"; Filename: "{app}\Ferry.exe"
Name: "{group}\Uninstall Ferry"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Ferry"; Filename: "{app}\Ferry.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Ferry.exe"; Description: "Launch Ferry"; Flags: nowait postinstall skipifsilent
