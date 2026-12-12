# GGU_VDOD Permanent Build Script
# Always builds into standard 'dist/GGU_VDOD' folder

$RepoRoot = $PSScriptRoot
$VenvPython = Join-Path $RepoRoot "venv\Scripts\python.exe"
$VenvPyInstaller = Join-Path $RepoRoot "venv\Scripts\pyinstaller.exe"
$SpecFile = Join-Path $RepoRoot "GGU_VDOD.spec"
$BuildDir = Join-Path $RepoRoot "build"
$DistAppDir = Join-Path $RepoRoot "dist\GGU_VDOD"
$DistExe = Join-Path $DistAppDir "GGU_VDOD.exe"
$DestFfmpeg = Join-Path $DistAppDir "ffmpeg"
$RepoFfmpegDir = Join-Path $RepoRoot "ffmpeg"
$RepoBinDir = Join-Path $RepoRoot "bin"
$TempCookiesDir = Join-Path $DistAppDir "temp_cookies"
$SrcDir = Join-Path $RepoRoot "src"
$IssFile = Join-Path $RepoRoot "installer\GGU_VDOD.iss"
$InstallerOutDir = Join-Path $RepoRoot "installer_output"

$NonInteractive = ($env:CI -eq "1" -or $env:CI -eq "true" -or $env:GGU_NO_PAUSE -eq "1")
$ExitCode = 0

function Complete-BuildScript {
    param([int]$Code)
    if (-not $NonInteractive) {
        Write-Host ""
        Write-Host "[INFO] Build finished. Press Enter to close this window..." -ForegroundColor Gray
        [void](Read-Host)
    }
    exit $Code
}

Write-Host "[INFO] Terminating active GGU_VDOD / FFmpeg processes..." -ForegroundColor Cyan
taskkill /F /IM GGU_VDOD.exe /T 2>$null
taskkill /F /IM ffmpeg.exe /T 2>$null
taskkill /F /IM ffprobe.exe /T 2>$null
Start-Sleep -Seconds 1

# Clean temporary folders
Write-Host "[INFO] Cleaning temporary build folders..." -ForegroundColor Cyan
Get-ChildItem -Path $RepoRoot -Filter "dist_v*" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path $RepoRoot -Filter "dist_old_*" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir -ErrorAction SilentlyContinue }

# Verify virtual environment and PyInstaller availability
if (-not (Test-Path $VenvPython)) {
    Write-Host "[ERROR] Virtual environment Python not found at '$VenvPython'. Create .\venv and install dependencies first." -ForegroundColor Red
    Complete-BuildScript -Code 1
}

$pyinstallerReady = $false
if (Test-Path $VenvPyInstaller) {
    $pyinstallerReady = $true
} else {
    & $VenvPython -m PyInstaller --version *> $null
    if ($LASTEXITCODE -eq 0) {
        $pyinstallerReady = $true
    }
}

if (-not $pyinstallerReady) {
    Write-Host "[INFO] PyInstaller not found in venv; installing pyinstaller>=6.0..." -ForegroundColor Yellow
    & $VenvPython -m pip install "pyinstaller>=6.0"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] Failed to install PyInstaller into '$VenvPython' (exit code $LASTEXITCODE)." -ForegroundColor Red
        Complete-BuildScript -Code $LASTEXITCODE
    }
}

# Generate a local, ignored module containing only the public Supabase URL and anon key.
# Process environment values take precedence over values in the repository .env file.
Write-Host "[INFO] Preparing public AMEBA Supabase build configuration..." -ForegroundColor Cyan
$BuildConfigScript = @'
import os
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
sys.path.insert(0, str(repo_root / "src"))
from ggu_vdod.config.ameba import _read_local_supabase_values

local_values = _read_local_supabase_values(repo_root / ".env")

def configured_value(name):
    return os.environ.get(name, "").strip() or str(local_values.get(name) or "").strip()

url = configured_value("AMEBA_SUPABASE_URL")
anon_key = configured_value("AMEBA_SUPABASE_ANON_KEY")
if not url or not anon_key:
    module_path = repo_root / "src" / "ggu_vdod" / "config" / "_build_supabase.py"
    module_path.unlink(missing_ok=True)
    print("[ERROR] AMEBA_SUPABASE_URL and AMEBA_SUPABASE_ANON_KEY must be set in the process environment or repository .env.")
    raise SystemExit(2)

module_path = repo_root / "src" / "ggu_vdod" / "config" / "_build_supabase.py"
module_path.write_text(
    f"DEFAULT_SUPABASE_URL = {url!r}\n"
    f"DEFAULT_SUPABASE_ANON_KEY = {anon_key!r}\n",
    encoding="utf-8",
)
'@
& $VenvPython -c $BuildConfigScript $RepoRoot
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Could not prepare the public AMEBA build configuration (exit code $LASTEXITCODE)." -ForegroundColor Red
    Complete-BuildScript -Code $LASTEXITCODE
}

# Execute PyInstaller into standard dist directory using GGU_VDOD.spec
Write-Host "[INFO] Running PyInstaller via GGU_VDOD.spec into permanent 'dist' directory..." -ForegroundColor Green
$originalPath = $env:Path
$env:Path = (($originalPath -split ';') | Where-Object {
    $_ -and $_ -notmatch '\\(poppler|libheif|jxrlib)\\'
}) -join ';'

Push-Location $RepoRoot
try {
    & $VenvPython -m PyInstaller --clean -y $SpecFile
    $pyinstallerExit = $LASTEXITCODE
} finally {
    Pop-Location
    $env:Path = $originalPath
}

if ($pyinstallerExit -eq 0) {
    Write-Host "[INFO] PyInstaller build succeeded! Bundling FFmpeg & FFprobe..." -ForegroundColor Green
    New-Item -ItemType Directory -Force -Path $DestFfmpeg | Out-Null

    $repoFfmpeg = Join-Path $RepoFfmpegDir "ffmpeg.exe"
    if (Test-Path $repoFfmpeg) {
        Copy-Item $repoFfmpeg -Destination (Join-Path $DestFfmpeg "ffmpeg.exe") -Force
    }
    $repoFfprobe = Join-Path $RepoFfmpegDir "ffprobe.exe"
    if (Test-Path $repoFfprobe) {
        Copy-Item $repoFfprobe -Destination (Join-Path $DestFfmpeg "ffprobe.exe") -Force
    }
    # qjs: prefer the permanent ffmpeg folder, fall back to the tracked bin copy
    $qjs_source = @(
        (Join-Path $RepoFfmpegDir "qjs.exe"),
        (Join-Path $RepoBinDir "qjs.exe")
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($qjs_source) {
        Copy-Item $qjs_source -Destination (Join-Path $DestFfmpeg "qjs.exe") -Force
    }
    Write-Host "[SUCCESS] Permanent build complete at '$DistExe'" -ForegroundColor Cyan

    # Remove runtime-generated user data from the staging folder before packaging
    Remove-Item -Recurse -Force $TempCookiesDir -ErrorAction SilentlyContinue

    # Compile the Windows installer when Inno Setup is available
    $iscc = @(
        "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
        "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
    ) | Where-Object { Test-Path $_ } | Select-Object -First 1
    $app_version = (& $VenvPython -c "import sys; sys.path.insert(0, sys.argv[1]); from ggu_vdod.core.version import PACKAGE_VERSION; print(PACKAGE_VERSION)" $SrcDir).Trim()
    if ($iscc) {
        Write-Host "[INFO] Building installer v$app_version with Inno Setup..." -ForegroundColor Green
        & $iscc "/DAppVersion=$app_version" "/DSourceDir=$DistAppDir" $IssFile
        if ($LASTEXITCODE -eq 0) {
            $installerExe = Join-Path $InstallerOutDir "GGU_VDOD-setup-v$app_version.exe"
            Write-Host "[SUCCESS] Installer ready: '$installerExe'" -ForegroundColor Cyan
        } else {
            Write-Host "[ERROR] Inno Setup compilation failed with exit code $LASTEXITCODE" -ForegroundColor Red
            $ExitCode = $LASTEXITCODE
        }
    } else {
        Write-Host "[WARN] Inno Setup 6 not found - skipping installer. Install it from https://jrsoftware.org/isdl.php to build GGU_VDOD-setup-*.exe" -ForegroundColor Yellow
    }
} else {
    Write-Host "[ERROR] PyInstaller build failed with exit code $pyinstallerExit" -ForegroundColor Red
    $ExitCode = $pyinstallerExit
}

Complete-BuildScript -Code $ExitCode
