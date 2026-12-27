; Inno Setup recipe for the Windows installer. Run from the repository root,
; after PyInstaller:
;     iscc /DAppVersion=1.2.3 packaging\windows\installer.iss
; Installs for the current user only, so Windows doesn't ask for an administrator.

#define AppName "Goodreads to StoryGraph"

[Setup]
AppId={{BA6FA858-02CC-4558-8317-C6A42E1026CD}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=Goodreads2Storygraph contributors
AppPublisherURL=https://github.com/timbroder/Goodreads2Storygraph
DefaultDirName={autopf}\{#AppName}
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
; The app may be syncing in the background. Its records are safe to interrupt.
CloseApplications=force
UninstallDisplayIcon={app}\{#AppName}.exe
SourceDir=..\..
OutputDir=dist\installers
OutputBaseFilename=Goodreads-to-StoryGraph-Windows

[InstallDelete]
; Files left from the previous version could be loaded by the new one
Type: filesandordirs; Name: "{app}\_internal"

[Files]
Source: "dist\{#AppName}\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\{#AppName}.exe"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppName}.exe"

[Registry]
; Set by desktop/autostart.py when daily syncing is turned on
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: none; ValueName: "GoodreadsToStoryGraph"; Flags: dontcreatekey uninsdeletevalue

[Run]
Filename: "{app}\{#AppName}.exe"; Description: "Open {#AppName}"; Flags: nowait postinstall skipifsilent
; Open the new version after the app has updated itself. See desktop/updater.py.
Filename: "{app}\{#AppName}.exe"; Flags: nowait; Check: IsUpdate

[Code]
function IsUpdate: Boolean;
begin
  Result := ExpandConstant('{param:UPDATE|0}') = '1';
end;

[UninstallRun]
; Delete saved passwords and sign the user out
Filename: "{app}\{#AppName}.exe"; Parameters: "--forget-logins"; RunOnceId: "ForgetLogins"

[UninstallDelete]
; The record of which books were copied stays, so that reinstalling doesn't copy
; them all again
Type: filesandordirs; Name: "{localappdata}\{#AppName}\browsers"
Type: filesandordirs; Name: "{localappdata}\{#AppName}\updates"
Type: filesandordirs; Name: "{localappdata}\{#AppName}\artifacts"
Type: filesandordirs; Name: "{localappdata}\{#AppName}\logs"
