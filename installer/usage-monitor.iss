; Package the already tested x64 application. Keep the directory writable for its adjacent log.
#define Product "Usage Monitor for Claude and Codex"
#define ExeName "UsageMonitorForClaudeAndCodex.exe"
#define Identity "UsageMonitorForClaudeAndCodex"
#ifdef SmokeId
  #define InstallId "MonitorSmoke" + SmokeId
#else
  #define InstallId Identity
#endif
#define AppKey "Software\" + InstallId

[Setup]
AppId={#InstallId}
AppName={#Product}
AppVersion={#AppVersion}
AppPublisher=Usage Monitor contributors
AppPublisherURL=https://github.com/regisbsb/usage-monitor-for-claude-and-codex
AppUpdatesURL=https://github.com/regisbsb/usage-monitor-for-claude-and-codex/releases/latest
VersionInfoVersion={#AppVersion}.0
VersionInfoProductVersion={#AppVersion}.0
#ifdef SmokeId
VersionInfoDescription=Monitor test {#SmokeId}
#else
VersionInfoDescription={#Product} Setup
#endif
PrivilegesRequired=lowest
SetupArchitecture=x64
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
DefaultDirName={localappdata}\Programs\{#InstallId}
DisableDirPage=yes
DisableProgramGroupPage=yes
UninstallDisplayIcon={app}\{#ExeName}
UninstallDisplayName={#Product}
SetupIconFile=..\usage_monitor.ico
OutputBaseFilename=UsageMonitorForClaudeAndCodex-Setup
SetupMutex={#InstallId}_Setup
CloseApplications=no
RestartApplications=no
Compression=none

[Tasks]
Name: dailyupdates; Description: "Check GitHub daily for application updates (ask before installing)"; Flags: unchecked

[Files]
Source: "{#AppExe}"; DestDir: "{app}"; DestName: "{#ExeName}"; Flags: replacesameversion

#ifndef SmokeId
[Icons]
Name: "{userprograms}\{#Product}"; Filename: "{app}\{#ExeName}"; WorkingDir: "{app}"
#endif

[Registry]
Root: HKCU; Subkey: "{#AppKey}"; Flags: uninsdeletekeyifempty
Root: HKCU; Subkey: "{#AppKey}"; ValueType: string; ValueName: "InstallDir"; ValueData: "{app}"; Flags: uninsdeletevalue
Root: HKCU; Subkey: "{#AppKey}"; ValueType: dword; ValueName: "CheckForAppUpdates"; ValueData: "{code:UpdateChoice}"; Flags: uninsdeletevalue

[Code]
const
  RunKey = 'Software\Microsoft\Windows\CurrentVersion\Run';

var
  LaunchCheck: TNewCheckBox;

function IsUpdate: Boolean;
var
  I: Integer;
begin
  Result := True;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), '/UPDATE') = 0 then Exit;
  Result := False;
end;

function UpdateChoice(Param: String): String;
var
  Choice: Cardinal;
begin
  if WizardSilent and RegQueryDWordValue(HKCU, '{#AppKey}', 'CheckForAppUpdates', Choice) then
    Result := IntToStr(Ord(Choice = 1))
  else
    Result := IntToStr(Ord(WizardIsTaskSelected('dailyupdates')));
end;

function QuotedDirectory(const Name: String): String;
var
  Path: String;
begin
  Path := GetEnv(Name);
  if (Path = '') or (Pos('"', Path) > 0) or not DirExists(Path) then
    Result := ''
  else begin
    Path := RemoveBackslashUnlessRoot(Path);
    { Escape a drive root's final backslash before the closing quote. }
    if Copy(Path, Length(Path), 1) = '\' then Path := Path + '\';
    Result := '"' + Path + '"';
  end;
end;

function RestartArguments: String;
begin
  Result := '--claude-config-dir=' + QuotedDirectory('CLAUDE_CONFIG_DIR') +
    ' --codex-home=' + QuotedDirectory('CODEX_HOME');
  if GetEnv('USAGE_MONITOR_UPDATE_VERBOSE') = '1' then Result := Result + ' --verbose';
end;

procedure CurPageChanged(CurPageID: Integer);
begin
  if (CurPageID <> wpFinished) or WizardSilent or IsUpdate or WizardForm.YesRadio.Visible then Exit;
  LaunchCheck := TNewCheckBox.Create(WizardForm);
  with LaunchCheck do begin
    Parent := WizardForm.FinishedPage;
    Left := WizardForm.RunList.Left;
    Top := WizardForm.RunList.Top;
    Width := WizardForm.RunList.Width;
    Height := ScaleY(22);
    Caption := 'Launch {#Product}';
    Checked := True;
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  Shell, Desktop, DesktopShell: Variant;
  Target, Params, Directory: String;
  ErrorCode: Integer;
begin
  if CurStep <> ssDone then Exit;
  if IsUpdate then
    Params := RestartArguments
  else begin
    if LaunchCheck = nil then Exit;
    if not LaunchCheck.Checked then Exit;
    Params := '';
  end;
  Directory := ExpandConstant('{app}');
  Target := ExpandConstant('{app}\{#ExeName}');
  { With PrivilegesRequired=lowest even postinstall children inherit Setup's
    RedirectionGuard, which blocks the junction used by the standalone Codex CLI.
    Ask the user's desktop to launch the monitor in its normal environment. }
  try
    Shell := CreateOleObject('Shell.Application');
    { IShellWindows.Item requires an unsigned VT_UI4 to select SWC_DESKTOP. }
    Desktop := Shell.Windows.Item(Cardinal(8));
    DesktopShell := Desktop.Document.Application;
    DesktopShell.ShellExecute(Target, Params, Directory, 'open', SW_SHOWNORMAL);
    Exit;
  except
    Log('Desktop shell unavailable. Launching directly with Setup protections.');
  end;
  if not ExecAsOriginalUser(Target, Params, Directory, SW_SHOWNORMAL, ewNoWait, ErrorCode) then
    SuppressibleMsgBox('Could not start {#Product}. Open it from the Start menu.', mbError, MB_OK, IDOK);
end;

{ Probe the specific binary. A process with another configuration can have a
  different mutex, and the one-file bootloader outlives the Python process. }
function CreateFile(Path: String; Access, Share: DWORD; Security: NativeInt;
  Disposition, Attributes: DWORD; Template: NativeInt): NativeInt;
  external 'CreateFileW@kernel32.dll stdcall';
function CloseHandle(Handle: NativeInt): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';

function CanReplace(const Path: String; Retries: Integer): Boolean;
var
  Handle: NativeInt;
begin
  Result := True;
  if not FileExists(Path) then Exit;
  repeat
    { GENERIC_WRITE, no sharing, OPEN_EXISTING. Never truncate or rename here. }
    Handle := CreateFile(Path, $40000000, 0, 0, 3, 0, 0);
    if Handle <> -1 then begin
      CloseHandle(Handle);
      Exit;
    end;
    if Retries = 0 then Break;
    Sleep(100);
    Retries := Retries - 1;
  until False;
  Result := False;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target, RegisteredDir: String;
  Registered: Boolean;
  Installed, Incoming: Int64;
  Retries, Comparison: Integer;
begin
  Target := ExpandConstant('{app}\{#ExeName}');
  Registered := RegQueryStringValue(HKCU, '{#AppKey}', 'InstallDir', RegisteredDir);
  if Registered and (CompareText(RegisteredDir, ExpandConstant('{app}')) <> 0) then begin
    Result := 'Use the original installation folder to upgrade Usage Monitor.';
    Exit;
  end;
  Retries := 0;
  if IsUpdate then begin
    if not Registered or not FileExists(Target) or
       (QuotedDirectory('CLAUDE_CONFIG_DIR') = '') or (QuotedDirectory('CODEX_HOME') = '') then begin
      Result := 'The existing installation or provider folders could not be verified.';
      Exit;
    end;
    Retries := 150;
  end;
  if not CanReplace(Target, Retries) then begin
    Result := 'Quit all instances using the installed Usage Monitor executable and try again.';
    Exit;
  end;
  if FileExists(Target) then begin
    if not Registered or not GetPackedVersion(Target, Installed) or not StrToVersion('{#AppVersion}.0', Incoming) then begin
      Result := 'Cannot verify the existing executable. Keep portable copies in a separate folder.';
      Exit;
    end;
    Comparison := ComparePackedVersion(Installed, Incoming);
    if (Comparison > 0) or ((Comparison = 0) and IsUpdate) then begin
      Result := 'The installed application is already at this version or newer.';
      Exit;
    end;
  end;
  Result := '';
end;

function InitializeUninstall: Boolean;
begin
  Result := CanReplace(ExpandConstant('{app}\{#ExeName}'), 0);
  if not Result then
    SuppressibleMsgBox('Quit all instances using the installed Usage Monitor executable before uninstalling.', mbError, MB_OK, IDOK);
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
var
  Names: TArrayOfString;
  I: Integer;
  Command, Prefix, Exe: String;
begin
  if Step <> usPostUninstall then Exit;
  Prefix := '{#InstallId}';
  Exe := '"' + ExpandConstant('{app}\{#ExeName}') + '"';
  if RegGetValueNames(HKCU, RunKey, Names) then
    for I := 0 to GetArrayLength(Names) - 1 do begin
      if ((Names[I] = Prefix) or (Pos(Prefix + '_', Names[I]) = 1)) and
          RegQueryStringValue(HKCU, RunKey, Names[I], Command) and
          (CompareText(Copy(Command + ' ', 1, Length(Exe) + 1), Exe + ' ') = 0) then
        RegDeleteValue(HKCU, RunKey, Names[I]);
    end;
end;
