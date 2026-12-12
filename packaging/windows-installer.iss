; Inno Setup script: builds RBRA-Billing-Setup.exe from the PyInstaller output in dist\RBRA Billing
#define AppVer GetEnv("RBRA_VERSION")
#if AppVer == ""
  #define AppVer "1.0.0"
#endif

[Setup]
AppId={{7C4B6E2A-9D1F-4E8B-A3C5-0F1E2D3C4B5A}
AppName=RBRA Billing
AppVersion={#AppVer}
AppPublisher=Residences at Brent Residents Association
DefaultDirName={autopf}\RBRA Billing
DefaultGroupName=RBRA Billing
DisableProgramGroupPage=yes
OutputDir=..\dist
OutputBaseFilename=RBRA-Billing-Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\RBRA Billing.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
PrivilegesRequired=admin
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes

[Tasks]
Name: "desktopicon"; Description: "Create a desktop icon"; GroupDescription: "Shortcuts:"
Name: "autostart"; Description: "Start RBRA Billing automatically when Windows starts (recommended for the office PC)"; GroupDescription: "Startup:"

[Files]
Source: "..\dist\RBRA Billing\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\RBRA Billing"; Filename: "{app}\RBRA Billing.exe"
Name: "{autodesktop}\RBRA Billing"; Filename: "{app}\RBRA Billing.exe"; Tasks: desktopicon
Name: "{userstartup}\RBRA Billing"; Filename: "{app}\RBRA Billing.exe"; Tasks: autostart

[Run]
; let phones on the office Wi-Fi reach the app (Windows often labels office Wi-Fi as "Public", so allow all profiles; the app itself requires a login)
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""RBRA Billing"""; Flags: runhidden; StatusMsg: "Configuring firewall..."
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall add rule name=""RBRA Billing"" dir=in action=allow program=""{app}\RBRA Billing.exe"" enable=yes profile=any"; Flags: runhidden
Filename: "{app}\RBRA Billing.exe"; Description: "Start RBRA Billing now"; Flags: nowait postinstall skipifsilent

[UninstallRun]
Filename: "{sys}\netsh.exe"; Parameters: "advfirewall firewall delete rule name=""RBRA Billing"""; Flags: runhidden; RunOnceId: "fwdel"

; Note: your data (database and photos) is kept in %LOCALAPPDATA%\RBRA Billing and is NOT removed on uninstall or upgrade.
