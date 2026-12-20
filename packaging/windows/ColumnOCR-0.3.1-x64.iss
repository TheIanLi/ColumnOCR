; SPDX-License-Identifier: MIT
; Reusable Inno Setup 7.x / 6.5+ installer script for 列摘 (ColumnOCR) 0.3.1 Windows x64
;
; Usage example (portable ISCC.exe, no global installation required):
;   ISCC.exe ^
;     /DAppVersion=0.3.1 ^
;     /DSourceStagingDir="D:\path\to\staging\app" ^
;     /DIconFile="D:\path\to\colocr.ico" ^
;     /DInfoBeforeFile="D:\path\to\WIZARD_NOTICE.txt" ^
;     /DOutputDir="D:\path\to\output" ^
;     ColumnOCR-0.3.1-x64.iss

#ifndef AppVersion
  #define AppVersion "0.3.1"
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

; Architecture: Windows 10/11 x64 only
MinVersion=10.0
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible

; Per-user local installation without administrator elevation (no UAC, no HKLM/Program Files writes)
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
var
  CachedInstallDir: String;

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
