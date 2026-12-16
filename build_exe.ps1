# AMEBA Studio (GGU_VDOD) Permanent Build Script
# Drag-and-drop into PowerShell from any working directory to build the latest
# code cleanly into 'dist\GGU_VDOD' (and build the Inno Setup installer if available).

$RepoRoot = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
$VenvPython = Join-Path $RepoRoot "venv\Scripts\python.exe"
$VenvPyInstaller = Join-Path $RepoRoot "venv\Scripts\pyinstaller.exe"
$RequirementsFile = Join-Path $RepoRoot "requirements.txt"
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

Write-Host "[INFO] Building AMEBA Studio from '$RepoRoot'..." -ForegroundColor Cyan
Write-Host "[INFO] Terminating active GGU_VDOD / FFmpeg processes..." -ForegroundColor Cyan
foreach ($procName in @("GGU_VDOD.exe", "ffmpeg.exe", "ffprobe.exe", "qjs.exe")) {
    taskkill /F /IM $procName /T *> $null
}
Start-Sleep -Seconds 1

# Clean temporary and previous build output folders so stale artifacts never persist
Write-Host "[INFO] Cleaning previous build and dist folders..." -ForegroundColor Cyan
Get-ChildItem -Path $RepoRoot -Filter "dist_v*" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
Get-ChildItem -Path $RepoRoot -Filter "dist_old_*" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir -ErrorAction SilentlyContinue }
if (Test-Path $DistAppDir) {
    Remove-Item -Recurse -Force $DistAppDir -ErrorAction SilentlyContinue
    if (Test-Path $DistAppDir) {
        Start-Sleep -Seconds 1
        Remove-Item -Recurse -Force $DistAppDir -ErrorAction SilentlyContinue
    }
    if (Test-Path $DistAppDir) {
        Write-Host "[ERROR] Could not remove '$DistAppDir'. Close any running app or Explorer window inside it and retry." -ForegroundColor Red
        Complete-BuildScript -Code 1
    }
}

# Verify virtual environment, runtime dependencies, and PyInstaller availability
if (-not (Test-Path $VenvPython)) {
    Write-Host "[ERROR] Virtual environment Python not found at '$VenvPython'. Create .\venv and install dependencies first." -ForegroundColor Red
    Complete-BuildScript -Code 1
}

Write-Host "[INFO] Verifying Python runtime dependencies..." -ForegroundColor Cyan
$DepsCheckScript = @'
import importlib
required = (
    "PySide6",
    "yt_dlp",
    "curl_cffi",
    "qframelesswindow",
    "PIL",
    "bs4",
    "gallery_dl",
    "httpx",
    "httpcore",
    "h11",
    "anyio",
    "certifi",
    "idna",
    "dotenv",
)
missing = []
for mod in required:
    try:
        importlib.import_module(mod)
    except Exception:
        missing.append(mod)
if missing:
    print("MISSING:" + ",".join(missing))
    raise SystemExit(1)
'@
$DepsCheckScript | & $VenvPython -
if ($LASTEXITCODE -ne 0) {
    if (Test-Path $RequirementsFile) {
        Write-Host "[INFO] Installing/updating dependencies from requirements.txt..." -ForegroundColor Yellow
        & $VenvPython -m pip install -r $RequirementsFile
        if ($LASTEXITCODE -ne 0) {
            Write-Host "[ERROR] Failed to install dependencies from '$RequirementsFile' (exit code $LASTEXITCODE)." -ForegroundColor Red
            Complete-BuildScript -Code $LASTEXITCODE
        }
    } else {
        Write-Host "[ERROR] Missing runtime dependencies and '$RequirementsFile' was not found." -ForegroundColor Red
        Complete-BuildScript -Code 1
    }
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

# Preflight import check against src/ before launching PyInstaller
Write-Host "[INFO] Verifying latest AMEBA Studio source modules..." -ForegroundColor Cyan
$PreflightScript = @'
import sys
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1])))
import ggu_vdod.app
import ggu_vdod.auth.service
import ggu_vdod.ui.qt.auth_gate_window
import ggu_vdod.ui.qt.account_popover
import ggu_vdod.ui.qt.images_widget
import ggu_vdod.ui.qt.main_window
'@
$PreflightScript | & $VenvPython - $SrcDir
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ERROR] Source module import check failed (exit code $LASTEXITCODE)." -ForegroundColor Red
    Complete-BuildScript -Code $LASTEXITCODE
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
$BuildConfigScript | & $VenvPython - $RepoRoot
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

    # Remove any runtime-generated or local-only files from the staging folder before packaging
    Remove-Item -Recurse -Force $TempCookiesDir -ErrorAction SilentlyContinue
    foreach ($staleFile in @(".env", "settings.json", "auth_session.dpapi", "auth_sessions.json", "auth_sessions.dat")) {
        $stalePath = Join-Path $DistAppDir $staleFile
        if (Test-Path $stalePath) {
            Remove-Item -Force $stalePath -ErrorAction SilentlyContinue
        }
    }

    # Verify essential packaged outputs exist
    $expectedOutputs = @(
        $DistExe,
        (Join-Path $DistAppDir "_internal\ggu_vdod\locales\en.json"),
        (Join-Path $DistAppDir "_internal\assets\branding\icon.ico"),
        (Join-Path $DistAppDir "_internal\assets\fonts\Inter.ttf")
    )
    $missingOutputs = $expectedOutputs | Where-Object { -not (Test-Path $_) }
    if ($missingOutputs) {
        Write-Host "[ERROR] Build completed but expected output files are missing:" -ForegroundColor Red
        $missingOutputs | ForEach-Object { Write-Host "  - $_" -ForegroundColor Red }
        Complete-BuildScript -Code 1
    }

    Write-Host "[SUCCESS] Permanent build complete at '$DistExe'" -ForegroundColor Cyan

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
