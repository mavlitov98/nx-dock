; Установщик NX Dock для Windows (Inno Setup 6).
; Сборка: iscc /DAppVersion=1.1.0 packaging\windows\installer.iss

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6E0C9D52-7F55-4C4B-9C1A-4E2B3F1A9D10}
AppName=NX Dock
AppVersion={#AppVersion}
AppPublisher=NX Dock
AppPublisherURL=https://github.com/mavlitov98/nx-dock
DefaultDirName={localappdata}\Programs\NX Dock
DefaultGroupName=NX Dock
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
OutputDir=..\..\dist
OutputBaseFilename=NX-Dock-{#AppVersion}-setup
SetupIconFile=nxdock.ico
UninstallDisplayIcon={app}\NX Dock.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

[Languages]
Name: "ru"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "en"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"

[Files]
Source: "..\..\dist\NX Dock\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\NX Dock"; Filename: "{app}\NX Dock.exe"
Name: "{autodesktop}\NX Dock"; Filename: "{app}\NX Dock.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\NX Dock.exe"; Description: "{cm:LaunchProgram,NX Dock}"; Flags: nowait postinstall skipifsilent
