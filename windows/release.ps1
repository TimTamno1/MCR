# Builds MRC+.exe, zips it and publishes it as a GitHub release on TimTamno1/MCR (apps then auto-update).
# Usage: .\release.ps1   (bump VERSION in mrcplus\updater.py first)
$ErrorActionPreference = "Continue"
Set-Location $PSScriptRoot
$ver = (Select-String mrcplus\updater.py -Pattern '^VERSION = "(.+)"').Matches[0].Groups[1].Value
& .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name "MRC+" --paths . `
  --add-data "mrcplus\web;mrcplus\web" --add-data "mrcplus\assets;mrcplus\assets" `
  --collect-all openvino --collect-all sounddevice --collect-all mediapipe --hidden-import mrcplus.app --hidden-import mrcplus.calib_session MRCPlus.py 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { throw "build failed" }
Copy-Item "READ ME FIRST.txt" "dist\MRC+\" -Force
$zip = "dist\MRC+ for Windows.zip"; Remove-Item $zip -ErrorAction SilentlyContinue
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::CreateFromDirectory("$PWD\dist\MRC+", "$PWD\$zip", [IO.Compression.CompressionLevel]::Optimal, $true)
$iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
if (-not (Test-Path $iscc)) { $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
& $iscc /Q "/DAppVersion=$ver" installer.iss
if ($LASTEXITCODE -ne 0) { throw "installer build failed" }
$notes = if ($args[0]) { $args[0] } else { "Download and run MRC+ Setup.exe. Already installed? Open MRC+ -> Updates -> Check for updates." }
if ($env:MRC_NOPUBLISH) { "built, not published"; return }
gh release create "v$ver" "dist\MRC+ Setup.exe" $zip -R TimTamno1/MCR -t "MRC+ $ver" -n $notes
