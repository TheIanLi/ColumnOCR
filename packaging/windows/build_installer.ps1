# SPDX-License-Identifier: MIT
# Reusable local build script for ColumnOCR Windows x64 Inno Setup installer.
# No global installations, no registry/PATH edits, no privilege elevation.

param(
    [Parameter(Mandatory = $true)]
    [string]$IsccPath,

    [Parameter(Mandatory = $true)]
    [string]$StagingDir,

    [Parameter(Mandatory = $true)]
    [string]$IconFile,

    [Parameter(Mandatory = $true)]
    [string]$OutputDir,

    [string]$IssScript = "",
    [string]$InfoBeforeFile = "",
    [string]$AppVersion = "0.3.1",
    [string]$TempDir = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $IssScript) { $IssScript = Join-Path $ScriptDir "ColumnOCR-0.3.1-x64.iss" }
if (-not $InfoBeforeFile) { $InfoBeforeFile = Join-Path $ScriptDir "WIZARD_NOTICE.txt" }

foreach ($required in @($IsccPath, $StagingDir, $IconFile, $IssScript, $InfoBeforeFile)) {
    if (-not (Test-Path $required)) {
        throw "Required path not found: $required"
    }
}

if (-not (Test-Path (Join-Path $StagingDir "列摘.exe"))) {
    throw "Staging directory does not contain 列摘.exe: $StagingDir"
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
if ($TempDir -ne "") {
    New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
    $env:TEMP = $TempDir
    $env:TMP = $TempDir
}

$argsList = @(
    "/DAppVersion=$AppVersion",
    "/DSourceStagingDir=$StagingDir",
    "/DIconFile=$IconFile",
    "/DInfoBeforeFile=$InfoBeforeFile",
    "/DOutputDir=$OutputDir",
    $IssScript
)

Write-Output "=== Running portable Inno Setup Compiler (ISCC) ==="
Write-Output "ISCC: $IsccPath"
Write-Output "Script: $IssScript"
& $IsccPath @argsList
if ($LASTEXITCODE -ne 0) {
    throw "ISCC failed with exit code $LASTEXITCODE"
}

$outExe = Join-Path $OutputDir "ColumnOCR-$AppVersion-Setup-x64.exe"
if (-not (Test-Path $outExe)) {
    throw "Expected installer not produced: $outExe"
}

$hash = (Get-FileHash -Algorithm SHA256 -Path $outExe).Hash.ToLowerInvariant()
$size = (Get-Item $outExe).Length
Write-Output "=== INSTALLER_BUILD_OK ==="
Write-Output "Output: $outExe"
Write-Output "Size:   $size bytes"
Write-Output "SHA256: $hash"
