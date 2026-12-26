# Build Waveform_Installer.exe (the app folder + its installer) on Windows.
# Usage: powershell -ExecutionPolicy Bypass -File build.ps1
$ErrorActionPreference = "Stop"

if (-not (Test-Path ".venv")) {
    Write-Host "Creating venv..."
    python -m venv .venv
}

& .\.venv\Scripts\python.exe -m pip install --upgrade pip -q
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt -q
& .\.venv\Scripts\python.exe -m pip install pyinstaller -q

Write-Host "Building the app folder (dist\Waveform)..."
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm --clean dictation.spec

Write-Host "Building the installer..."
& .\.venv\Scripts\python.exe -m PyInstaller --noconfirm installer.spec

Write-Host "Done. Download to ship: dist\Waveform_Installer.exe"