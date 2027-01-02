; Helm (guanjia) Windows Setup Script for Inno Setup 6
#ifndef AppVersion
  #define AppVersion "1.2.2"
#endif
#ifndef StageDir
  #define StageDir "..\..\dist\stage"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif

[Setup]
AppId={{8F9E6C42-3A71-4D8C-A4F1-7B2E9D1C5A01}
AppName=Helm
AppVersion={#AppVersion}
AppPublisher=bystery
AppPublisherURL=https://github.com/bystery/Helm
AppSupportURL=https://github.com/bystery/Helm/issues
DefaultDirName={localappdata}\Programs\Helm
DefaultGroupName=Helm
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename=Helm-{#AppVersion}-x64-setup
SetupIconFile={#StageDir}\app\runtime\mcp\panel\helm.ico
UninstallDisplayIcon={app}\Helm.exe
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
ChangesEnvironment=yes
CloseApplications=yes
DisableProgramGroupPage=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut (Helm)"; GroupDescription: "Shortcuts:"
Name: "addpath"; Description: "Add Helm CLI (guanjia-mcp / guanjia-panel) to user PATH"; GroupDescription: "Environment:"
Name: "firstrun"; Description: "Scan and import existing local CLI logins (read-only) on first launch"; GroupDescription: "First run:"
Name: "autostart"; Description: "Start Helm panel automatically on Windows sign-in"; GroupDescription: "Startup:"; Flags: unchecked

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Helm"; Filename: "{app}\Helm.exe"; IconFilename: "{app}\app\runtime\mcp\panel\helm.ico"
Name: "{autodesktop}\Helm"; Filename: "{app}\Helm.exe"; IconFilename: "{app}\app\runtime\mcp\panel\helm.ico"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "GuanjiaPanel"; ValueData: """{app}\python\pythonw.exe"" -X utf8 ""{app}\app\bin\launch_mcp.py"" --panel-daemon"; Flags: uninsdeletevalue; Tasks: autostart

[Run]
Filename: "{app}\bin\guanjia-first-run.exe"; StatusMsg: "Detecting local CLI tools and importing existing logins..."; Flags: runhidden waituntilterminated skipifsilent; Tasks: firstrun
Filename: "{app}\Helm.exe"; Description: "Launch Helm control panel"; Flags: nowait postinstall skipifsilent

[Code]
const
  EnvKey = 'Environment';
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';

procedure CleanupBeforeUninstall();
var
  AppDir, EscAppDir, PyExe, LauncherPy, CmdArgs: string;
  ResultCode: Integer;
begin
  AppDir := ExpandConstant('{app}');
  PyExe := AppDir + '\python\python.exe';
  LauncherPy := AppDir + '\app\bin\launch_mcp.py';
  if FileExists(PyExe) and FileExists(LauncherPy) then
  begin
    Exec(PyExe, '-X utf8 "' + LauncherPy + '" --uninstall-cleanup "' + AppDir + '"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
  // Release any Helm-owned python/launcher executables running under {app} so non-admin uninstall leaves no locked files.
  EscAppDir := AppDir;
  StringChangeEx(EscAppDir, '''', '''''', True);
  CmdArgs := '-NoProfile -WindowStyle Hidden -Command "'
    + '$root = [System.IO.Path]::GetFullPath(''' + EscAppDir + ''').TrimEnd(''\'') + ''\''; '
    + 'Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and $_.ExecutablePath.StartsWith($root, [System.StringComparison]::OrdinalIgnoreCase) } | '
    + 'ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"';
  if not Exec('pwsh.exe', CmdArgs, '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    Exec(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'), CmdArgs, '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  end;
end;

procedure AddToUserPath(const Dir: string);
var
  Paths, UpperPaths, UpperDir: string;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths) then
    Paths := '';
  UpperPaths := ';' + Uppercase(Paths) + ';';
  UpperDir := ';' + Uppercase(Dir) + ';';
  if Pos(UpperDir, UpperPaths) = 0 then
  begin
    if (Length(Paths) > 0) and (Paths[Length(Paths)] <> ';') then
      Paths := Paths + ';';
    Paths := Paths + Dir;
    RegWriteExpandStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths);
  end;
end;

procedure RemoveFromUserPath(const Dir: string);
var
  Paths, UpperPaths, UpperDir: string;
  P: Integer;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths) then
    Exit;
  UpperPaths := ';' + Uppercase(Paths) + ';';
  UpperDir := ';' + Uppercase(Dir) + ';';
  P := Pos(UpperDir, UpperPaths);
  while P > 0 do
  begin
    Delete(Paths, P, Length(Dir));
    StringChangeEx(Paths, ';;', ';', True);
    if (Length(Paths) > 0) and (Paths[1] = ';') then
      Delete(Paths, 1, 1);
    if (Length(Paths) > 0) and (Paths[Length(Paths)] = ';') then
      Delete(Paths, Length(Paths), 1);
    UpperPaths := ';' + Uppercase(Paths) + ';';
    P := Pos(UpperDir, UpperPaths);
  end;
  RegWriteExpandStringValue(HKEY_CURRENT_USER, EnvKey, 'Path', Paths);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if (CurStep = ssPostInstall) and WizardIsTaskSelected('addpath') then
    AddToUserPath(ExpandConstant('{app}\bin'));
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usUninstall then
  begin
    CleanupBeforeUninstall();
  end
  else if CurUninstallStep = usPostUninstall then
  begin
    RemoveFromUserPath(ExpandConstant('{app}\bin'));
    RegDeleteValue(HKEY_CURRENT_USER, RunKey, 'GuanjiaPanel');
  end;
end;
