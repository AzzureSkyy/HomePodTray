<#
.SYNOPSIS
  Builds HomePodTray: portable exe (PyInstaller) and installer (Inno Setup).

.OUTPUTS
  dist\HomePodTray.exe                 portable single exe (self-extracts to %TEMP% on launch)
  dist\HomePodTray-portable-<ver>.zip  portable folder (no extraction step - most robust with AV)
  dist\HomePodTray-Setup-<ver>.exe     installer with directory choice + uninstaller
#>
param(
	[switch]$SkipInstaller
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) {
	Write-Host "Creating venv..." -ForegroundColor Cyan
	python -m venv .venv
	& $py -m pip install --upgrade pip
}
& $py -m pip install -q -r requirements.txt pyinstaller

Write-Host "Generating icon..." -ForegroundColor Cyan
& $py build\make_icon.py

Write-Host "Running PyInstaller (portable one-file)..." -ForegroundColor Cyan
if (Test-Path dist\HomePodTray.exe) { Remove-Item dist\HomePodTray.exe -Force }
$env:HPT_ONEDIR = "0"
& $py -m PyInstaller --noconfirm --clean --distpath dist --workpath build\pyinstaller\onefile build\HomePodTray.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller (onefile) failed" }

Write-Host "Running PyInstaller (one-dir for installer)..." -ForegroundColor Cyan
if (Test-Path dist\HomePodTray-app) { Remove-Item dist\HomePodTray-app -Recurse -Force }
$env:HPT_ONEDIR = "1"
& $py -m PyInstaller --noconfirm --clean --distpath dist --workpath build\pyinstaller\onedir build\HomePodTray.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller (onedir) failed" }
Remove-Item Env:HPT_ONEDIR

$version = (& $py -c "import homepod_tray; print(homepod_tray.__version__)").Trim()
$zip = "dist\HomePodTray-portable-$version.zip"
Write-Host "Zipping portable folder -> $zip" -ForegroundColor Cyan
if (Test-Path $zip) { Remove-Item $zip -Force }
Get-ChildItem dist\HomePodTray-app\* -Include *.log, *.json, *.ico, pyatv.conf -File | Remove-Item -Force  # stray run artifacts
Copy-Item README.md dist\HomePodTray-app\README.md -Force
Compress-Archive -Path dist\HomePodTray-app\* -DestinationPath $zip -CompressionLevel Optimal

if (-not $SkipInstaller) {
	$iscc = @(
		"$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
		"${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe",
		"C:\ProgramData\chocolatey\bin\ISCC.exe"
	) | Where-Object { Test-Path $_ } | Select-Object -First 1
	if (-not $iscc) {
		Write-Warning "Inno Setup (ISCC.exe) not found - skipping installer. Install with: choco install innosetup"
	} else {
		Write-Host "Building installer..." -ForegroundColor Cyan
		& $iscc build\installer.iss
		if ($LASTEXITCODE -ne 0) { throw "Inno Setup failed" }
	}
}

Write-Host "`nDone:" -ForegroundColor Green
Get-ChildItem dist\*.exe, dist\*.zip | ForEach-Object { "  {0,-40} {1,8:N1} MB" -f $_.Name, ($_.Length / 1MB) }
if (Test-Path dist\HomePodTray-app) {
    $size = (Get-ChildItem dist\HomePodTray-app -Recurse -File | Measure-Object Length -Sum).Sum / 1MB
    "  {0,-40} {1,8:N1} MB  (one-dir, used by installer)" -f "HomePodTray-app\", $size
}
