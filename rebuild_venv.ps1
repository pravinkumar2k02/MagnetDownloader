# Rebuilds the .venv for this project from the base Python 3.13 install,
# installs requirements.txt and checks that tkinter works.
# The old environment is renamed to .venv_old (it is NOT deleted).

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

$basePy = Join-Path $env:LOCALAPPDATA "Programs\Python\Python313\python.exe"
if (-not (Test-Path $basePy)) { throw "Base Python not found: $basePy" }

# 1. Move the old environment out of the way
if (Test-Path ".venv") {
    $backup = ".venv_old"
    if (Test-Path $backup) { $backup = ".venv_old_" + (Get-Date -Format "yyyyMMdd_HHmmss") }
    Rename-Item ".venv" $backup
    Write-Host "Old environment renamed to $backup"
}

# 2. Create a fresh venv from the real Python 3.13 install
& $basePy -m venv .venv
if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

# 3. Install dependencies
& $venvPy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

# 4. Check tkinter inside the new venv (no window is shown)
$tkTest = "import tkinter; r = tkinter.Tk(); r.withdraw(); print('tkinter OK, Tcl/Tk', r.tk.call('info', 'patchlevel')); r.destroy()"
& $venvPy -c $tkTest

if ($LASTEXITCODE -ne 0) {
    # 5. Fallback: point Tcl/Tk at the base install every time the venv is activated
    Write-Host "tkinter failed inside the new venv - adding Tcl/Tk paths to Activate.ps1"
    $tclRoot = Join-Path (Split-Path $basePy) "tcl"
    $lines = @(
        "",
        "# Added by rebuild_venv.ps1: point Tcl/Tk at the base Python install",
        "`$env:TCL_LIBRARY = '$tclRoot\tcl8.6'",
        "`$env:TK_LIBRARY = '$tclRoot\tk8.6'"
    )
    Add-Content -Path ".venv\Scripts\Activate.ps1" -Value $lines
    $env:TCL_LIBRARY = "$tclRoot\tcl8.6"
    $env:TK_LIBRARY = "$tclRoot\tk8.6"
    & $venvPy -c $tkTest
    if ($LASTEXITCODE -ne 0) { throw "tkinter still fails - the base Python install may be damaged" }
}

Write-Host ""
Write-Host "Done. Now run:"
Write-Host "  .\.venv\Scripts\Activate.ps1"
Write-Host "  python torrent_downloader.py"
