# Builds the portable Windows app:   dist\MagnetDownloader.exe     (one file, no installer)
#
#   .\build_exe.ps1
#
# Portable means:
#   * nothing to install - copy MagnetDownloader.exe anywhere (Desktop, another PC, a USB stick) and run it;
#     Python does not have to be installed on that PC
#   * it keeps its settings, torrent list and progress in a "MagnetDownloader-data" folder right next to
#     the .exe, so you can move or copy both together; delete both and nothing is left on the PC
#   * it writes nothing to the Registry or the Start Menu unless you choose "Use for magnet links" in
#     its Settings (and that entry can be removed there again)
# Rebuilding replaces only the .exe; the data folder next to it is never touched.

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

# Runs a program and fails the build on a non-zero exit code.  (Windows PowerShell 5.1 would turn the
# harmless progress text these tools write to stderr into terminating errors, so errors are only
# judged by the exit code.)
function Invoke-Tool {
    param([string]$What, [string]$Program, [string[]]$Arguments)
    $saved = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Program @Arguments } finally { $ErrorActionPreference = $saved }
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE) - see the messages above." }
}

$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    throw "No .venv found in this folder. Run .\rebuild_venv.ps1 first."
}

# A running copy keeps its file locked; rebuilding over it would fail half-way.
$exePath = Join-Path $PSScriptRoot "dist\MagnetDownloader.exe"
$running = Get-Process -Name MagnetDownloader -ErrorAction SilentlyContinue |
    Where-Object { $_.Path -eq $exePath }
if ($running) {
    throw "Magnet Downloader is running from dist\. Quit it (tray icon -> Quit) and run this again."
}

Write-Host "1/4  Checking build tools..."
Invoke-Tool "pip install" $venvPy @("-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-r", "requirements-build.txt")

Write-Host "2/4  Preparing icon and version info..."
if (-not (Test-Path "assets\app.ico") -or -not (Test-Path "assets\app.png")) {
    Invoke-Tool "icon generation" $venvPy @("tools\make_icon.py")
}
$versionFile = Join-Path $PSScriptRoot "build\version_info.txt"
Invoke-Tool "version info generation" $venvPy @("tools\make_version_info.py", $versionFile)

Write-Host "3/4  Building the single-file exe (about a minute)..."
Invoke-Tool "PyInstaller" $venvPy @(
    "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN",
    "--onefile", "--windowed",
    "--name", "MagnetDownloader",
    "--icon", (Join-Path $PSScriptRoot "assets\app.ico"),
    "--version-file", $versionFile,
    "--add-data", ((Join-Path $PSScriptRoot "assets") + ";assets"),
    "--distpath", (Join-Path $PSScriptRoot "dist"),
    "--workpath", (Join-Path $PSScriptRoot "build\pyinstaller"),
    "--specpath", (Join-Path $PSScriptRoot "build"),
    (Join-Path $PSScriptRoot "torrent_downloader.py"))
if (-not (Test-Path $exePath)) { throw "Build finished but $exePath is missing" }
Remove-Item (Join-Path $PSScriptRoot "build") -Recurse -Force -ErrorAction SilentlyContinue   # temp files only

Write-Host "4/4  Done."
Write-Host ("     {0}  ({1:N1} MB)" -f $exePath, ((Get-Item $exePath).Length / 1MB))
Write-Host ""
Write-Host "Copy that one file wherever you like and double-click it."
