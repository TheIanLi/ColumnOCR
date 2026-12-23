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
    [string]$AppVersion = "0.3.2",
    [string]$VCRedistUrl = "",
    [string]$VCRedistSha256 = "",
    [string]$TempDir = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
if (-not $IssScript) { $IssScript = Join-Path $ScriptDir "ColumnOCR-0.3.2-x64.iss" }
if (-not $InfoBeforeFile) { $InfoBeforeFile = Join-Path $ScriptDir "WIZARD_NOTICE.txt" }

foreach ($required in @($IsccPath, $StagingDir, $IconFile, $IssScript, $InfoBeforeFile)) {
    if (-not (Test-Path $required)) {
        throw "Required path not found: $required"
    }
}

if (-not (Test-Path (Join-Path $StagingDir "列摘.exe"))) {
    throw "Staging directory does not contain 列摘.exe: $StagingDir"
}

if ($VCRedistUrl -ne "" -and $VCRedistUrl -notmatch '^https://') {
    throw "VCRedistUrl must use https:// : $VCRedistUrl"
}

if ($VCRedistSha256 -ne "" -and $VCRedistSha256 -notmatch '^[0-9a-fA-F]{64}$') {
    throw "VCRedistSha256 must be a 64-character hex string: $VCRedistSha256"
}

$zeroSha = "0" * 64
$effectiveShaIsPlaceholder = $false
if ($VCRedistSha256 -ne "") {
    if ($VCRedistSha256.ToLowerInvariant() -eq $zeroSha) {
        $effectiveShaIsPlaceholder = $true
    }
} else {
    $issContent = Get-Content -Raw -Encoding UTF8 -Path $IssScript
    if ($issContent -match '#define\s+VCRedistSha256\s+"0{64}"') {
        $effectiveShaIsPlaceholder = $true
    }
}
if ($effectiveShaIsPlaceholder) {
    Write-Warning "VCRedistSha256 is still the 64-zero placeholder. Runtime auto-download will be blocked until a verified SHA-256 is provided."
}

New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null
if ($TempDir -ne "") {
    New-Item -ItemType Directory -Force -Path $TempDir | Out-Null
    $env:TEMP = $TempDir
    $env:TMP = $TempDir
}

$argsList = @(
    "/Q",
    "/DAppVersion=$AppVersion",
    "/DSourceStagingDir=$StagingDir",
    "/DIconFile=$IconFile",
    "/DInfoBeforeFile=$InfoBeforeFile",
    "/DOutputDir=$OutputDir"
)
if ($VCRedistUrl -ne "") {
    $argsList += "/DVCRedistUrl=$VCRedistUrl"
}
if ($VCRedistSha256 -ne "") {
    $argsList += "/DVCRedistSha256=$($VCRedistSha256.ToLowerInvariant())"
}
$argsList += $IssScript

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
