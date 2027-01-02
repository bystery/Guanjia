<#
.SYNOPSIS
  Build standalone Windows stage, portable zip, and Inno Setup installer for Helm (guanjia).
.DESCRIPTION
  Produces a zero-dependency Windows distribution bundling:
    - Official Python 3.12 embeddable runtime
    - Optional official Node.js 22 win-x64 runtime (enabled by default for out-of-the-box CLI bridges)
    - Native lightweight Win64 launchers: Helm.exe, bin\guanjia-mcp.exe, bin\guanjia-panel.exe, bin\guanjia-first-run.exe
    - Portable zip (Helm-<version>-win-x64-portable.zip)
    - Inno Setup installer (Helm-<version>-x64-setup.exe) when ISCC.exe is available
#>
param(
    [string]$Version = "",
    [string]$PythonVersion = "3.12.9",
    [string]$NodeVersion = "22.14.0",
    [switch]$SkipNode,
    [switch]$SkipInstaller,
    [switch]$SkipPortableZip
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$DistDir = Join-Path $RepoRoot "dist"
$StageDir = Join-Path $DistDir "stage"
$CacheDir = Join-Path $DistDir "cache"

if (-not $Version) {
    $pyproject = Get-Content (Join-Path $RepoRoot "pyproject.toml") -Raw
    if ($pyproject -match '(?m)^version\s*=\s*"([^"]+)"') {
        $Version = $Matches[1]
    } else {
        throw "Could not read project version from pyproject.toml"
    }
}
$Version = $Version.TrimStart("v")
Write-Host "Building Helm $Version Windows bundle..."

New-Item -ItemType Directory -Force -Path $DistDir, $CacheDir | Out-Null
if (Test-Path $StageDir) {
    Remove-Item -Recurse -Force $StageDir
}
New-Item -ItemType Directory -Force -Path $StageDir, (Join-Path $StageDir "bin"), (Join-Path $StageDir "app"), (Join-Path $StageDir "python") | Out-Null

function Get-CachedFile([string]$Url, [string]$DestPath) {
    if (Test-Path $DestPath) {
        Write-Host "Using cached $(Split-Path $DestPath -Leaf)"
        return
    }
    Write-Host "Downloading $Url ..."
    Invoke-WebRequest -Uri $Url -OutFile $DestPath -UseBasicParsing
}

# 1. Bundle Python embeddable runtime
$pyZipName = "python-$PythonVersion-embed-amd64.zip"
$pyZip = Join-Path $CacheDir $pyZipName
Get-CachedFile "https://www.python.org/ftp/python/$PythonVersion/$pyZipName" $pyZip
Expand-Archive -Path $pyZip -DestinationPath (Join-Path $StageDir "python") -Force

$pthFile = Get-ChildItem (Join-Path $StageDir "python") -Filter "python*._pth" | Select-Object -First 1
if (-not $pthFile) {
    throw "python*._pth not found in embeddable runtime"
}
$pyZipEntry = (Get-ChildItem (Join-Path $StageDir "python") -Filter "python*.zip" | Select-Object -First 1).Name
@(
    $pyZipEntry
    "."
    "..\app"
    "..\app\runtime\guanjia"
    "import site"
) -join "`r`n" | Set-Content -Path $pthFile.FullName -Encoding ascii

# 2. Bundle Node.js 22 single executable (optional)
if (-not $SkipNode) {
    $nodeDir = Join-Path $StageDir "node"
    New-Item -ItemType Directory -Force -Path $nodeDir | Out-Null
    $localNode = Get-Command node -ErrorAction SilentlyContinue
    $localVer = if ($localNode) { (& $localNode.Source --version).Trim().TrimStart("v") } else { "" }
    if ($localNode -and $localVer -eq $NodeVersion) {
        Write-Host "Using local Node.js v$localVer from $($localNode.Source)"
        Copy-Item $localNode.Source (Join-Path $nodeDir "node.exe") -Force
    } else {
        $nodeZipName = "node-v$NodeVersion-win-x64.zip"
        $nodeZip = Join-Path $CacheDir $nodeZipName
        Get-CachedFile "https://nodejs.org/dist/v$NodeVersion/$nodeZipName" $nodeZip
        $nodeExtract = Join-Path $CacheDir "node-v$NodeVersion-extract"
        if (Test-Path $nodeExtract) { Remove-Item -Recurse -Force $nodeExtract }
        Expand-Archive -Path $nodeZip -DestinationPath $nodeExtract -Force
        $nodeExe = Join-Path $nodeExtract "node-v$NodeVersion-win-x64\node.exe"
        if (-not (Test-Path $nodeExe)) { throw "node.exe not found inside $nodeZipName" }
        Copy-Item $nodeExe (Join-Path $nodeDir "node.exe") -Force
        Remove-Item -Recurse -Force $nodeExtract
    }
}

# 3. Copy Helm application sources (cleanly excluding __pycache__ / .pyc)
$appDir = Join-Path $StageDir "app"
New-Item -ItemType Directory -Force -Path (Join-Path $appDir "bin") | Out-Null
Copy-Item (Join-Path $RepoRoot "bin\launch_mcp.py") (Join-Path $appDir "bin\launch_mcp.py") -Force
Copy-Item (Join-Path $RepoRoot "pyproject.toml") (Join-Path $appDir "pyproject.toml") -Force
Copy-Item (Join-Path $RepoRoot "LICENSE") (Join-Path $appDir "LICENSE") -Force

$runtimeSrc = Join-Path $RepoRoot "runtime"
$runtimeDst = Join-Path $appDir "runtime"
Get-ChildItem -Path $runtimeSrc -Recurse -File | Where-Object {
    $_.FullName -notmatch '\\__pycache__\\' -and $_.Extension -notin @(".pyc", ".pyo")
} | ForEach-Object {
    $rel = $_.FullName.Substring($runtimeSrc.Length).TrimStart("\")
    $target = Join-Path $runtimeDst $rel
    New-Item -ItemType Directory -Force -Path (Split-Path $target -Parent) | Out-Null
    Copy-Item $_.FullName $target -Force
}

# 4. Compile native Win64 launcher executables with inbox .NET Framework csc.exe
$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $csc)) {
    throw "csc.exe not found at $csc"
}
$launcherCs = Join-Path $PSScriptRoot "launcher.cs"
$iconPath = Join-Path $RepoRoot "runtime\mcp\panel\helm.ico"

function Build-Launcher([string]$OutPath, [string]$TargetKind, [string[]]$Defines, [switch]$WithIcon) {
    $argsList = @("/nologo", "/optimize+", "/platform:x64", "/target:$TargetKind", "/out:$OutPath")
    foreach ($d in $Defines) { $argsList += "/define:$d" }
    if ($WithIcon -and (Test-Path $iconPath)) { $argsList += "/win32icon:$iconPath" }
    $argsList += $launcherCs
    & $csc @argsList
    if ($LASTEXITCODE -ne 0) { throw "Failed to compile $OutPath" }
}

Build-Launcher (Join-Path $StageDir "Helm.exe") "winexe" @("HELM_GUI", "DEFAULT_PANEL_START") -WithIcon
Build-Launcher (Join-Path $StageDir "bin\guanjia-mcp.exe") "exe" @() -WithIcon
Build-Launcher (Join-Path $StageDir "bin\guanjia-panel.exe") "winexe" @("HELM_GUI", "DEFAULT_PANEL_START") -WithIcon
Build-Launcher (Join-Path $StageDir "bin\guanjia-first-run.exe") "exe" @("DEFAULT_FIRST_RUN") -WithIcon

# 5. Smoke-test staged standalone binary before packaging
Write-Host "Running standalone binary smoke test..."
$probeOut = & (Join-Path $StageDir "bin\guanjia-mcp.exe") --probe
if ($LASTEXITCODE -ne 0) { throw "Staged guanjia-mcp.exe --probe failed" }
$probeJson = $probeOut | ConvertFrom-Json
if (-not $probeJson.found -or -not $probeJson.version) { throw "Staged probe returned invalid payload" }
if ($probeJson.version -ne $Version) { throw "Staged probe version ($($probeJson.version)) does not match target version ($Version)" }
if (-not $SkipNode) {
    $bundledNodeVer = (& (Join-Path $StageDir "node\node.exe") --version).Trim()
    if (-not $bundledNodeVer.StartsWith("v")) { throw "Bundled node.exe smoke test failed" }
    Write-Host "Smoke test OK: version=$($probeJson.version), node=$bundledNodeVer"
} else {
    Write-Host "Smoke test OK: version=$($probeJson.version)"
}

# 6. Portable ZIP
if (-not $SkipPortableZip) {
    $zipPath = Join-Path $DistDir "Helm-$Version-win-x64-portable.zip"
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    Compress-Archive -Path (Join-Path $StageDir "*") -DestinationPath $zipPath -CompressionLevel Optimal
    Write-Host "Created portable archive: $zipPath"
}

# 7. Inno Setup single-file setup.exe
if (-not $SkipInstaller) {
    $isccCmd = Get-Command iscc -ErrorAction SilentlyContinue
    $iscc = if ($isccCmd) { $isccCmd.Source } else { $null }
    if (-not $iscc) {
        foreach ($cand in @(
            "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
            "C:\Program Files\Inno Setup 6\ISCC.exe",
            "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
        )) {
            if (Test-Path $cand) { $iscc = $cand; break }
        }
    }
    if (-not $iscc) {
        Write-Warning "Inno Setup (ISCC.exe) not found locally; skipped setup.exe build (portable zip and stage are ready)."
    } else {
        $iss = Join-Path $PSScriptRoot "helm.iss"
        & $iscc "/DAppVersion=$Version" "/DStageDir=$StageDir" "/DOutputDir=$DistDir" $iss
        if ($LASTEXITCODE -ne 0) { throw "ISCC.exe failed with exit code $LASTEXITCODE" }
        Write-Host "Created Windows installer: $(Join-Path $DistDir "Helm-$Version-x64-setup.exe")"
    }
}
