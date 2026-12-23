; SPDX-License-Identifier: MIT
; Reusable Inno Setup 7.x installer script for 列摘 (ColumnOCR) 0.3.2 Windows x64
;
; Usage example (portable ISCC.exe, no global installation required):
;   ISCC.exe ^
;     /DAppVersion=0.3.2 ^
;     /DSourceStagingDir="D:\path\to\staging\app" ^
;     /DIconFile="D:\path\to\colocr.ico" ^
;     /DInfoBeforeFile="D:\path\to\WIZARD_NOTICE.txt" ^
;     /DOutputDir="D:\path\to\output" ^
;     /DVCRedistUrl="https://aka.ms/vc14/vc_redist.x64.exe" ^
;     /DVCRedistSha256="<64-hex-sha256>" ^
;     ColumnOCR-0.3.2-x64.iss

#ifndef AppVersion
  #define AppVersion "0.3.2"
#endif
#ifndef SourceStagingDir
  #define SourceStagingDir "..\staging\app"
#endif
#ifndef IconFile
  #define IconFile "..\assets\colocr.ico"
#endif
#ifndef InfoBeforeFile
  #define InfoBeforeFile "WIZARD_NOTICE.txt"
#endif
#ifndef OutputDir
  #define OutputDir "..\output"
#endif

; Official Microsoft VC++ x64 Redistributable HTTPS URL & pinned SHA-256
; (override via /DVCRedistUrl=... and /DVCRedistSha256=... when updating the pinned release).
#ifndef VCRedistUrl
  #define VCRedistUrl "https://aka.ms/vc14/vc_redist.x64.exe"
#endif
#ifndef VCRedistSha256
  #define VCRedistSha256 "7aca0477c32519e54d888102ecf02495c8c05f83d61858a73bf75958ddc29835"
#endif
#ifndef VCRedistLearnUrl
  #define VCRedistLearnUrl "https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist"
#endif

; Minimum required x64 system VC++ runtime DLL version (14.40.0.0 = VS 2022 17.10+,
; preventing MSVCP140.dll < 14.40 constexpr std::mutex crashes without falsely
; blocking 14.40 / 14.42 / 14.44 / 14.50+ installations).
#ifndef VCRedistMinMajor
  #define VCRedistMinMajor 14
#endif
#ifndef VCRedistMinMinor
  #define VCRedistMinMinor 40
#endif
#ifndef VCRedistMinRev
  #define VCRedistMinRev 0
#endif
#ifndef VCRedistMinBuild
  #define VCRedistMinBuild 0
#endif

#define AppNameDisplay "列摘 (ColumnOCR)"
#define AppShortName "列摘"
#define AppExeName "列摘.exe"
#define AppPublisherName "ColumnOCR Contributors (TheIanLi)"
#define AppRepoURL "https://github.com/TheIanLi/ColumnOCR"

[Setup]
; Stable AppId for future in-place upgrades and clean uninstallation (never change across 0.x/1.x upgrades)
AppId={{B7F4E2A9-4D63-4B8E-9C1A-8E5D2F10C020}
AppName={#AppNameDisplay}
AppVersion={#AppVersion}
AppVerName={#AppNameDisplay} {#AppVersion}
AppPublisher={#AppPublisherName}
AppPublisherURL={#AppRepoURL}
AppSupportURL={#AppRepoURL}
AppUpdatesURL={#AppRepoURL}

; Architecture & OS floor: Windows 10 Version 1809 (Build 17763) / Windows 11 x64 only
MinVersion=10.0.17763
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

; Per-user local installation without administrator elevation (no UAC, no HKLM/Program Files writes).
; Never elevate ColumnOCR Setup itself just for VC++ runtime repair; only Microsoft's official
; vc_redist.x64.exe requests elevation when the user explicitly consents to install it.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=

; New installations prefer an available local D: drive ({autopf} resolves to %LOCALAPPDATA%\Programs under lowest privilege)
DefaultDirName={code:ChooseInstallDir}
DefaultGroupName={#AppShortName}
DisableDirPage=no
DisableProgramGroupPage=no
AllowNoIcons=yes

; Upgrade continuity
UsePreviousAppDir=yes
UsePreviousGroup=yes
UsePreviousTasks=yes
CloseApplications=yes
RestartApplications=no

; UI, branding, icon, and MIT/offline/prerequisite notice
WizardStyle=modern dynamic
SetupIconFile={#IconFile}
UninstallDisplayIcon={app}\{#AppExeName}
UninstallDisplayName={#AppNameDisplay} {#AppVersion}
InfoBeforeFile={#InfoBeforeFile}

; Output and compression
OutputDir={#OutputDir}
OutputBaseFilename=ColumnOCR-{#AppVersion}-Setup-x64
Compression=lzma2/normal
SolidCompression=yes
DiskSpanning=no
Uninstallable=yes

; Version metadata on Setup EXE
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName={#AppNameDisplay}
VersionInfoProductVersion={#AppVersion}
VersionInfoDescription={#AppNameDisplay} Windows x64 安装程序
VersionInfoCopyright=Copyright (c) 2026 TheIanLi — MIT License (See LICENSE.txt and THIRD_PARTY_LICENSES.txt)

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式（若桌面已存在同名快捷方式则自动跳过，不覆盖）"; GroupDescription: "{cm:AdditionalIcons}"

[Dirs]
; Register only these runtime directories, including pre-existing empty ones on upgrade.
Name: "{app}\_internal\rapid_layout\models"; Flags: uninsalwaysuninstall
Name: "{app}\_internal\rapid_table\models"; Flags: uninsalwaysuninstall

[Files]
; Install verified application payload, licenses, documentation, and source archive.
; Do NOT bundle vc_redist.x64.exe or copy Microsoft VC++ runtime DLLs here.
; Standard Inno Setup uninstall removes ONLY files installed by this section and empty directories it created.
; No [UninstallDelete] recursive deletion is used so user files in or near {app} are never wiped.
Source: "{#SourceStagingDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
; Start Menu shortcuts (per-user)
Name: "{group}\{#AppShortName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExeName}"; Comment: "列摘 (ColumnOCR) {#AppVersion} — 本地离线表格与文字识别工具"
Name: "{group}\使用说明"; Filename: "{app}\使用说明.txt"; WorkingDir: "{app}"
Name: "{group}\许可协议与第三方说明"; Filename: "{app}\THIRD_PARTY_LICENSES.txt"; WorkingDir: "{app}"
Name: "{group}\卸载 {#AppShortName}"; Filename: "{uninstallexe}"

; Optional Desktop shortcut: strictly skip if a same-name link already exists on the user's desktop.
; Because Check returns False when an existing link is present, Inno Setup neither overwrites it
; nor records it in the uninstall log (so uninstalling will also leave any pre-existing link untouched).
Name: "{autodesktop}\{#AppShortName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\{#AppExeName}"; Comment: "列摘 (ColumnOCR) {#AppVersion} — 本地离线表格与文字识别工具"; Tasks: desktopicon; Check: ShouldCreateDesktopShortcut

[Run]
; Optional launch after installation finishes (skipped during silent/unattended runs)
Filename: "{app}\{#AppExeName}"; Description: "{cm:LaunchProgram,{#AppShortName}}"; WorkingDir: "{app}"; Flags: nowait postinstall skipifsilent

[Code]
const
  VCRedistUrl = '{#VCRedistUrl}';
  VCRedistSha256 = '{#VCRedistSha256}';
  VCRedistLearnUrl = '{#VCRedistLearnUrl}';
  VCRedistFileName = 'vc_redist.x64.exe';
  VCRedistZeroSha256 = '0000000000000000000000000000000000000000000000000000000000000000';
  ERROR_CANCELLED = 1223;
  VCRedistExitSuccess = 0;
  VCRedistExitUserCancel = 1602;
  VCRedistExitAlreadyInstalled = 1638;
  VCRedistExitRebootInitiated = 1641;
  VCRedistExitRebootRequired = 3010;
  { Signed 32-bit Integer equivalents of HRESULT_FROM_WIN32(...) exit codes. }
  VCRedistExitHrCancelled = -2147023673;        { 0x800704C7 }
  VCRedistExitHrUserCancel = -2147023294;       { 0x80070642 }
  VCRedistExitHrAlreadyInstalled = -2147023258; { 0x80070666 }
  VCRedistExitHrRebootInitiated = -2147023255;  { 0x80070669 }
  VCRedistExitHrRebootRequired = -2147021886;   { 0x80070BC2 }

var
  CachedInstallDir: String;
  DownloadPage: TDownloadWizardPage;
  VCRedistNeedsRestart: Boolean;

function DriveTypeW(Root: String): Cardinal;
  external 'GetDriveTypeW@kernel32.dll stdcall';

function InternalDisk: Boolean;
var
  Locator, Service, Items, Obj: Variant;
  DiskNo, Bus: Integer;
begin
  Result := False;
  try
    Locator := CreateOleObject('WbemScripting.SWbemLocator');
    Service := Locator.ConnectServer('.', 'root\Microsoft\Windows\Storage');
    { DriveLetter is a CIM Char16; 68 denotes D. }
    Items := Service.ExecQuery('SELECT DiskNumber FROM MSFT_Partition WHERE DriveLetter=68');
    if Items.Count <> 1 then Exit;
    Obj := Items.ItemIndex(0);
    DiskNo := Obj.Properties_.Item('DiskNumber').Value;
    Items := Service.ExecQuery('SELECT BusType FROM MSFT_Disk WHERE Number=' + IntToStr(DiskNo));
    if Items.Count <> 1 then Exit;
    Obj := Items.ItemIndex(0);
    Bus := Obj.Properties_.Item('BusType').Value;
    { ATA, RAID, SAS, SATA, MMC, NVMe. Unknown or external media fall back. }
    Result := (Bus = 3) or (Bus = 8) or (Bus = 10) or (Bus = 11) or (Bus = 13) or (Bus = 17);
  except
    Log('Disk type unavailable; using per-user folder.');
  end;
end;

function PreferDataDrive: Boolean;
var
  FreeBytes, TotalBytes: Int64;
  Probe: String;
begin
  Result := False;
  if DriveTypeW('D:\') <> 3 then Exit;
  if not GetSpaceOnDisk64('D:\', FreeBytes, TotalBytes) then Exit;
  if FreeBytes < 536870912 then Exit;
  if FileExists('D:\ColumnOCR') or DirExists('D:\ColumnOCR') then Exit;
  if not InternalDisk then Exit;
  Probe := 'D:\' + ExtractFileName(ExpandConstant('{tmp}')) + '-ColumnOCR-test';
  if not CreateDir(Probe) then Exit;
  try
    Result := SaveStringToFile(Probe + '\write.tmp', 'ok', False);
  finally
    if Result then Result := DeleteFile(Probe + '\write.tmp');
    if not RemoveDir(Probe) then Result := False;
  end;
end;

function ChooseInstallDir(Param: String): String;
begin
  if CachedInstallDir = '' then begin
    CachedInstallDir := ExpandConstant('{autopf}\ColumnOCR');
    if PreferDataDrive then CachedInstallDir := 'D:\ColumnOCR';
    Log('ColumnOCR suggested directory: ' + CachedInstallDir);
  end;
  Result := CachedInstallDir;
end;

function ShouldCreateDesktopShortcut: Boolean;
var
  DesktopLink: String;
begin
  DesktopLink := ExpandConstant('{autodesktop}\{#AppShortName}.lnk');
  Result := not FileExists(DesktopLink);
end;

function GetVCRedistMinVersion: Int64;
begin
  Result := PackVersionComponents(
    {#VCRedistMinMajor},
    {#VCRedistMinMinor},
    {#VCRedistMinRev},
    {#VCRedistMinBuild});
end;

{ Resolve a DLL inside the real 64-bit System32 directory.
  In a 32-bit installer on 64-bit Windows, ApplyPathRedirRulesForCurrentProcess(True, ...)
  rewrites System32 -> Sysnative to bypass WOW64 redirection; in a 64-bit installer it
  keeps System32 unchanged. }
function ResolveX64SystemDllPath(const DllName: String): String;
begin
  Result := ApplyPathRedirRulesForCurrentProcess(True, ExpandConstant('{sys}\') + DllName);
end;

function CheckOneX64SystemDll(const DllName: String; const MinVer: Int64; var DetailLine: String): Boolean;
var
  DllPath: String;
  FileVer: Int64;
begin
  Result := False;
  DetailLine := '';
  DllPath := ResolveX64SystemDllPath(DllName);

  if not FileExists(DllPath) then begin
    DetailLine := Format('  - %s：缺失（未在 64 位系统目录中找到）', [DllName]);
    Log('VC++ x64 DLL missing: ' + DllPath);
    Exit;
  end;

  if not GetPackedVersion(DllPath, FileVer) then begin
    DetailLine := Format('  - %s：无法读取版本号（文件可能受损）', [DllName]);
    Log('VC++ x64 DLL unreadable version: ' + DllPath);
    Exit;
  end;

  if ComparePackedVersion(FileVer, MinVer) < 0 then begin
    DetailLine := Format('  - %s：版本过旧（当前 %s，需要 %s 及以上）', [DllName,
      VersionToStr(FileVer), VersionToStr(MinVer)]);
    Log('VC++ x64 DLL outdated: ' + DllPath + ' (' + VersionToStr(FileVer) + ' < ' + VersionToStr(MinVer) + ')');
    Exit;
  end;

  Log('VC++ x64 DLL OK: ' + DllPath + ' (' + VersionToStr(FileVer) + ')');
  Result := True;
end;

{ Inspect actual 64-bit system DLLs directly (never rely only on registry keys). }
function CheckVCRuntimeX64(var MissingSummary: String): Boolean;
var
  DllNames: array[0..4] of String;
  I: Integer;
  MinVer: Int64;
  DetailLine: String;
begin
  DllNames[0] := 'VCRUNTIME140.dll';
  DllNames[1] := 'VCRUNTIME140_1.dll';
  DllNames[2] := 'MSVCP140.dll';
  DllNames[3] := 'MSVCP140_1.dll';
  DllNames[4] := 'MSVCP140_2.dll';

  MinVer := GetVCRedistMinVersion;
  MissingSummary := '';
  Result := True;

  for I := 0 to 4 do begin
    if not CheckOneX64SystemDll(DllNames[I], MinVer, DetailLine) then begin
      Result := False;
      if MissingSummary <> '' then
        MissingSummary := MissingSummary + #13#10;
      MissingSummary := MissingSummary + DetailLine;
    end;
  end;
end;

function IsHexChar(const Ch: Char): Boolean;
begin
  Result :=
    ((Ch >= '0') and (Ch <= '9')) or
    ((Ch >= 'a') and (Ch <= 'f')) or
    ((Ch >= 'A') and (Ch <= 'F'));
end;

function IsValidConfiguredSha256(const Hash: String): Boolean;
var
  Normalized: String;
  I: Integer;
begin
  Result := False;
  Normalized := Lowercase(Trim(Hash));
  if Length(Normalized) <> 64 then Exit;
  if Normalized = VCRedistZeroSha256 then Exit;
  for I := 1 to 64 do begin
    if not IsHexChar(Normalized[I]) then Exit;
  end;
  Result := True;
end;

function IsValidHttpsUrl(const Url: String): Boolean;
begin
  Result := Pos('https://', Lowercase(Trim(Url))) = 1;
end;

function VCRedistOfficialLinksText: String;
begin
  Result :=
    '微软官方说明页：' + VCRedistLearnUrl + #13#10 +
    '微软官方 x64 直链：' + VCRedistUrl;
end;

function FormatExitCode(const Code: Integer): String;
begin
  Result := Format('%d (0x%.8X)', [Code, Code]);
end;

function IsVCRedistCancelExitCode(const Code: Integer): Boolean;
begin
  Result :=
    (Code = VCRedistExitUserCancel) or
    (Code = ERROR_CANCELLED) or
    (Code = VCRedistExitHrUserCancel) or
    (Code = VCRedistExitHrCancelled);
end;

function IsVCRedistRebootInitiatedExitCode(const Code: Integer): Boolean;
begin
  Result :=
    (Code = VCRedistExitRebootInitiated) or
    (Code = VCRedistExitHrRebootInitiated);
end;

function IsVCRedistRebootRequiredExitCode(const Code: Integer): Boolean;
begin
  Result :=
    (Code = VCRedistExitRebootRequired) or
    (Code = VCRedistExitHrRebootRequired);
end;

function IsVCRedistRebootExitCode(const Code: Integer): Boolean;
begin
  Result :=
    IsVCRedistRebootRequiredExitCode(Code) or
    IsVCRedistRebootInitiatedExitCode(Code);
end;

function IsVCRedistAlreadyInstalledExitCode(const Code: Integer): Boolean;
begin
  Result :=
    (Code = VCRedistExitAlreadyInstalled) or
    (Code = VCRedistExitHrAlreadyInstalled);
end;

function PendingFileRenameNeutralNote: String;
begin
  Result :=
    '注：安装等待期间检测到系统全局待重启文件更新记录（PendingFileRenameOperations）发生变化；' +
    '该记录为系统级共享状态，可能由其他后台程序或系统更新引起，不能直接判定为微软运行库导致。';
end;

procedure CleanupTempFile(const FilePath: String);
begin
  if FileExists(FilePath) then
    DeleteFile(FilePath);
end;

procedure InitializeWizard;
begin
  VCRedistNeedsRestart := False;
  DownloadPage := CreateDownloadPage(
    '正在下载 Microsoft Visual C++ x64 运行库',
    '正在通过 HTTPS 从微软官方地址下载并校验 SHA-256，请稍候……',
    nil);
  DownloadPage.ShowBaseNameInsteadOfUrl := True;
end;

function EnsureVCRuntimeInteractive: Boolean;
var
  MissingSummary, TempExe, ExpectedSha256, ActualSha256, ErrMsg, LowerErr: String;
  ChecksumBefore, ChecksumAfter, ExitCodeText, PendingNote: String;
  ButtonLabels: TArrayOfString;
  Choice, ErrorCode, ExitCode: Integer;
  Launched, PendingFileRenameChanged, DllReady: Boolean;
begin
  if VCRedistNeedsRestart then begin
    MsgBox('请先重启 Windows，再重新运行列摘安装包。', mbInformation, MB_OK);
    Result := False;
    Exit;
  end;
  if CheckVCRuntimeX64(MissingSummary) then begin
    Result := True;
    Exit;
  end;

  Result := False;
  SetArrayLength(ButtonLabels, 2);
  ButtonLabels[0] := '同意从微软官方下载并安装运行库';
  ButtonLabels[1] := '暂不下载，稍后手动安装';

  Choice := TaskDialogMsgBox(
    '需要安装或更新 Microsoft Visual C++ x64 运行库',
    '安装列摘前检测到 64 位系统目录缺少或版本过旧的运行库组件：' + #13#10 +
    MissingSummary + #13#10#13#10 +
    '说明：本安装包未捆绑微软 DLL，也不会提升列摘本身的免管理员安装权限。' + #13#10 +
    '若您同意修复，安装程序将：' + #13#10 +
    '1. 通过 HTTPS 从微软官方地址下载 ' + VCRedistFileName + ' 并校验固定 SHA-256；' + #13#10 +
    '2. 校验通过后启动微软官方交互式安装向导（由您自行阅读协议并确认管理员授权，绝不静默接受许可）；' + #13#10 +
    '3. 待微软安装向导结束后自动复验，通过后继续安装列摘。' + #13#10#13#10 +
    '如处于离线环境或希望手动安装，可先选择取消，手动安装后再重新点击“安装”或重开本程序：' + #13#10 +
    VCRedistOfficialLinksText,
    mbConfirmation,
    MB_YESNO,
    ButtonLabels,
    0);

  if Choice <> IDYES then begin
    Log('User declined VC++ x64 runtime download/install.');
    Exit;
  end;

  ExpectedSha256 := Lowercase(Trim(VCRedistSha256));
  if (not IsValidHttpsUrl(VCRedistUrl)) or (not IsValidConfiguredSha256(ExpectedSha256)) then begin
    Log('VC++ download blocked: URL or SHA-256 is not validly configured.');
    MsgBox(
      '当前安装包的微软运行库 HTTPS 地址或固定 SHA-256 校验值配置无效，已拒绝下载与执行。' + #13#10#13#10 +
      '请先从微软官方页面手动下载并安装 Visual C++ x64 运行库，完成后回到本界面点击“安装”重试：' + #13#10 +
      VCRedistOfficialLinksText,
      mbCriticalError,
      MB_OK);
    Exit;
  end;

  TempExe := ExpandConstant('{tmp}\') + VCRedistFileName;
  CleanupTempFile(TempExe);

  DownloadPage.Clear;
  DownloadPage.Add(VCRedistUrl, VCRedistFileName, ExpectedSha256);
  DownloadPage.Show;
  try
    try
      DownloadPage.Download;
    except
      CleanupTempFile(TempExe);
      if DownloadPage.AbortedByUser then begin
        Log('VC++ x64 download aborted by user.');
        MsgBox(
          '已取消下载微软 Visual C++ x64 运行库。列摘尚未写入任何文件。' + #13#10#13#10 +
          '您可以再次点击“安装”重试，或手动从微软官方下载安装后继续：' + #13#10 +
          VCRedistOfficialLinksText,
          mbInformation,
          MB_OK);
      end else begin
        ErrMsg := GetExceptionMessage;
        LowerErr := Lowercase(ErrMsg);
        Log('VC++ x64 download/verification failed: ' + ErrMsg);
        if (Pos('哈希', ErrMsg) > 0) or (Pos('hash', LowerErr) > 0) or (Pos('sha', LowerErr) > 0) then begin
          MsgBox(
            '下载文件的 SHA-256 校验失败，安装程序已删除临时文件并拒绝执行。' + #13#10#13#10 +
            '可能原因：微软官方安装包已发布新版本导致校验值变化，或网络传输异常。' + #13#10 +
            '请直接访问微软官方页面手动下载并安装 Visual C++ x64 运行库，完成后点击“安装”重试：' + #13#10 +
            VCRedistOfficialLinksText,
            mbCriticalError,
            MB_OK);
        end else begin
          MsgBox(
            '无法从微软官方地址下载 Visual C++ x64 运行库（可能处于离线状态、代理受限或网络异常）。' + #13#10 +
            '详细信息：' + ErrMsg + #13#10#13#10 +
            '重试路径：联网后再次点击“安装”重试，或在其他联网设备从微软官方页面下载后离线安装，再重新运行列摘安装程序：' + #13#10 +
            VCRedistOfficialLinksText,
            mbError,
            MB_OK);
        end;
      end;
      Exit;
    end;
  finally
    DownloadPage.Hide;
  end;

  { Defense in depth: verify SHA-256 once more right before launching. }
  try
    if not FileExists(TempExe) then
      ActualSha256 := ''
    else
      ActualSha256 := Lowercase(GetSHA256OfFile(TempExe));
  except
    ActualSha256 := '';
  end;

  if ActualSha256 <> ExpectedSha256 then begin
    CleanupTempFile(TempExe);
    Log('VC++ x64 post-download SHA-256 verification failed. Refusing to execute.');
    MsgBox(
      'SHA-256 复验未通过，已删除临时文件并拒绝执行。' + #13#10#13#10 +
      '请访问微软官方页面手动下载并安装 Visual C++ x64 运行库，完成后点击“安装”重试：' + #13#10 +
      VCRedistOfficialLinksText,
      mbCriticalError,
      MB_OK);
    Exit;
  end;

  Log('Launching official Microsoft vc_redist.x64.exe interactively (no silent switches).');
  ChecksumBefore := MakePendingFileRenameOperationsChecksum;
  Launched := ShellExec('', TempExe, '', '', SW_SHOWNORMAL, ewWaitUntilTerminated, ErrorCode);
  ChecksumAfter := MakePendingFileRenameOperationsChecksum;
  CleanupTempFile(TempExe);

  if not Launched then begin
    ExitCodeText := FormatExitCode(ErrorCode);
    Log(Format('Failed to launch vc_redist.x64.exe. ErrorCode=%s (%s)', [ExitCodeText, SysErrorMessage(ErrorCode)]));
    if ErrorCode = ERROR_CANCELLED then begin
      MsgBox(
        '您取消了管理员权限确认（UAC），微软 Visual C++ x64 运行库尚未安装。' + #13#10 +
        '错误码：' + ExitCodeText + #13#10#13#10 +
        '列摘本身无需管理员权限，但系统运行库需要管理员权限写入 64 位系统目录。' + #13#10 +
        '重试路径：点击“安装”再次尝试授权，或请管理员从微软官方页面手动安装后重新运行列摘安装程序：' + #13#10 +
        VCRedistOfficialLinksText,
        mbError,
        MB_OK);
    end else begin
      MsgBox(
        '启动微软 Visual C++ x64 运行库安装程序失败。' + #13#10 +
        '系统提示：' + SysErrorMessage(ErrorCode) + #13#10 +
        '错误码：' + ExitCodeText + #13#10#13#10 +
        '重试路径：可点击“安装”重试，或从微软官方页面手动下载安装后重新运行列摘安装程序：' + #13#10 +
        VCRedistOfficialLinksText,
        mbError,
        MB_OK);
    end;
    Exit;
  end;

  ExitCode := ErrorCode;
  ExitCodeText := FormatExitCode(ExitCode);
  PendingFileRenameChanged := (ChecksumBefore <> ChecksumAfter);
  Log(Format('vc_redist.x64.exe exited with code %s (global PendingFileRenameOperations changed=%d).', [ExitCodeText, Ord(PendingFileRenameChanged)]));

  PendingNote := '';
  if PendingFileRenameChanged then
    PendingNote := #13#10#13#10 + PendingFileRenameNeutralNote;

  { Actual 64-bit system DLL re-verification remains the final gate for every exit code. }
  DllReady := CheckVCRuntimeX64(MissingSummary);

  if IsVCRedistRebootExitCode(ExitCode) then begin
    VCRedistNeedsRestart := True;
    if IsVCRedistRebootInitiatedExitCode(ExitCode) then
      ErrMsg := '微软运行库安装程序已发起 Windows 重启。'
    else
      ErrMsg := '微软运行库安装程序要求重启 Windows 后完成更新。';
    Log('Runtime reboot required: ' + ExitCodeText);
    MsgBox(ErrMsg + #13#10 + '退出码：' + ExitCodeText + #13#10 +
      '列摘尚未安装。请保存工作，重启后重新运行列摘安装包。', mbInformation, MB_OK);
    Exit;
  end;

  if IsVCRedistCancelExitCode(ExitCode) then begin
    Log('VC++ x64 installer cancelled by user (exit code ' + ExitCodeText + ', DllReady=' + IntToStr(Ord(DllReady)) + ').');
    if DllReady then begin
      MsgBox(
        '您取消了微软 Visual C++ x64 运行库安装向导（错误码：' + ExitCodeText + '），列摘尚未写入任何文件。' + #13#10 +
        '当前复验显示 64 位系统目录运行库已满足要求。' + #13#10#13#10 +
        '重试路径：如确认继续安装列摘，请再次点击“安装”；如需重新检查运行库，可访问微软官方页面：' + #13#10 +
        VCRedistOfficialLinksText,
        mbInformation,
        MB_OK);
    end else begin
      MsgBox(
        '您取消了微软 Visual C++ x64 运行库安装向导（错误码：' + ExitCodeText + '），列摘尚未写入任何文件。' + #13#10 +
        '当前 64 位系统目录复验结果：' + #13#10 +
        MissingSummary + #13#10#13#10 +
        '重试路径：可直接点击“安装”重试，或从微软官方页面手动下载安装后重新运行列摘安装程序：' + #13#10 +
        VCRedistOfficialLinksText,
        mbInformation,
        MB_OK);
    end;
    Exit;
  end;

  if ExitCode = VCRedistExitSuccess then begin
    if DllReady then begin
      if PendingFileRenameChanged then begin
        Log('VC++ x64 installer exited 0 and DLLs verified; global PendingFileRenameOperations changed during wait.');
        MsgBox(
          '微软 Visual C++ x64 运行库安装完成且 64 位系统目录复验通过，接下来将继续安装列摘。' + #13#10#13#10 +
          PendingFileRenameNeutralNote + #13#10 +
          '建议在列摘安装完成后视情况重启一次电脑。',
          mbInformation,
          MB_OK);
      end else begin
        Log('VC++ x64 installer exited 0 and DLLs verified.');
      end;
      Result := True;
      Exit;
    end;

    Log('VC++ x64 installer exited 0 but DLL re-verification still failed.');
    MsgBox(
      '微软 Visual C++ x64 运行库安装程序返回成功（退出码：' + ExitCodeText + '），但 64 位系统目录实际 DLL 复验仍未通过：' + #13#10 +
      MissingSummary + PendingNote + #13#10#13#10 +
      '重试路径：如系统存在待重启更新，请先重启 Windows 后重新运行列摘安装程序；否则可点击“安装”重试，或从微软官方页面手动下载安装后重试：' + #13#10 +
      VCRedistOfficialLinksText,
      mbError,
      MB_OK);
    Exit;
  end;

  if IsVCRedistAlreadyInstalledExitCode(ExitCode) then begin
    if DllReady then begin
      if PendingFileRenameChanged then begin
        Log('VC++ x64 installer reported existing/newer version (exit code ' + ExitCodeText + ') and DLLs verified; global PendingFileRenameOperations changed.');
        MsgBox(
          '微软运行库安装程序提示系统已存在同系列或更新版本（退出码：' + ExitCodeText + '），且 64 位系统目录实际 DLL 复验已通过，接下来将继续安装列摘。' + #13#10#13#10 +
          PendingFileRenameNeutralNote + #13#10 +
          '建议在列摘安装完成后视情况重启一次电脑。',
          mbInformation,
          MB_OK);
      end else begin
        Log('VC++ x64 installer reported existing/newer version (exit code ' + ExitCodeText + ') and DLLs verified.');
      end;
      Result := True;
      Exit;
    end;

    Log('VC++ x64 installer reported existing/newer version (exit code ' + ExitCodeText + ') but DLL re-verification failed.');
    MsgBox(
      '微软运行库安装程序提示系统已存在其他或更新版本（错误码：' + ExitCodeText + '），但 64 位系统目录实际 DLL 复验仍未通过：' + #13#10 +
      MissingSummary + PendingNote + #13#10#13#10 +
      '可能原因：系统中已登记的 Visual C++ x64 运行库文件损坏、不完整，或尚未重启生效。' + #13#10 +
      '重试路径：请先在 Windows“已安装的应用”中修复或重装现有 Microsoft Visual C++ x64 运行库（必要时先重启系统），或从微软官方页面手动安装后重新点击“安装”重试：' + #13#10 +
      VCRedistOfficialLinksText,
      mbError,
      MB_OK);
    Exit;
  end;

  { All other non-zero exit codes }
  Log('VC++ x64 installer failed with exit code ' + ExitCodeText + ' (DllReady=' + IntToStr(Ord(DllReady)) + ').');
  if DllReady then begin
    MsgBox(
      '微软 Visual C++ x64 运行库安装程序异常退出（错误码：' + ExitCodeText + '），列摘尚未写入任何文件。' + #13#10 +
      '尽管当前 64 位系统目录 DLL 复验已满足最低版本，但安装程序返回了错误码，建议先确认运行库安装完整。' + PendingNote + #13#10#13#10 +
      '重试路径：可先检查是否有其他安装程序占用或重启系统后手动修复，再重新点击“安装”继续：' + #13#10 +
      VCRedistOfficialLinksText,
      mbError,
      MB_OK);
  end else begin
    MsgBox(
      '微软 Visual C++ x64 运行库安装失败（错误码：' + ExitCodeText + '），64 位系统目录实际 DLL 复验未通过：' + #13#10 +
      MissingSummary + PendingNote + #13#10#13#10 +
      '重试路径：请先结束其他正在进行的 Windows 安装任务或重启系统，再点击“安装”重试；也可从微软官方页面手动下载安装后重新运行列摘安装程序：' + #13#10 +
      VCRedistOfficialLinksText,
      mbError,
      MB_OK);
  end;
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  if (CurPageID = wpReady) and (not WizardSilent) then
    Result := EnsureVCRuntimeInteractive
  else
    Result := True;
end;

{ Final fail-closed guard right before files are written.
  In /SILENT or /VERYSILENT mode, missing/outdated runtime fails immediately with
  no network access and exit code 7. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  MissingSummary: String;
begin
  Result := '请先重启 Windows，再重新运行列摘安装包。';
  if VCRedistNeedsRestart then Exit;
  Result := '';
  if CheckVCRuntimeX64(MissingSummary) then Exit;

  Log('Pre-install VC++ x64 runtime check failed (Silent=' + IntToStr(Ord(WizardSilent)) + ').');
  if WizardSilent then begin
    Result :=
      '静默安装已中止：检测到 64 位系统目录缺少或版本过旧的 Microsoft Visual C++ x64 运行库，静默模式不会自动联网下载。' + #13#10 +
      MissingSummary + #13#10#13#10 +
      '请先从微软官方手动下载并安装 Visual C++ x64 运行库后重试：' + #13#10 +
      VCRedistOfficialLinksText;
  end else begin
    Result :=
      '未检测到满足要求的 64 位 Microsoft Visual C++ x64 运行库，安装已中止且未写入应用文件：' + #13#10 +
      MissingSummary + #13#10#13#10 +
      '请先安装或更新微软官方运行库（如刚完成更新请重启电脑），再重新运行列摘安装程序：' + #13#10 +
      VCRedistOfficialLinksText;
  end;
end;
