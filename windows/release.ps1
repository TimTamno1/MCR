# Builds MRC+.exe, zips it and publishes it as a GitHub release on TimTamno1/MCR (apps then auto-update).
# Usage: .\release.ps1   (bump VERSION in mrcplus\updater.py first)
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$ver = (Select-String mrcplus\updater.py -Pattern '^VERSION = "(.+)"').Matches[0].Groups[1].Value
& .venv\Scripts\python.exe -m PyInstaller --noconfirm --clean --windowed --name "MRC+" --paths . `
  --add-data "mrcplus\web;mrcplus\web" --add-data "mrcplus\assets;mrcplus\assets" `
  --collect-all openvino --collect-all sounddevice --hidden-import mrcplus.app --hidden-import mrcplus.calib_session MRCPlus.py
Copy-Item "READ ME FIRST.txt" "dist\MRC+\" -Force
$zip = "dist\MRC+ for Windows.zip"; Remove-Item $zip -ErrorAction SilentlyContinue
Add-Type -AssemblyName System.IO.Compression.FileSystem
[IO.Compression.ZipFile]::CreateFromDirectory("$PWD\dist\MRC+", "$PWD\$zip", [IO.Compression.CompressionLevel]::Optimal, $true)
gh release create "v$ver" $zip -R TimTamno1/MCR -t "MRC+ $ver" -n "Download 'MRC+ for Windows.zip', unzip, run MRC+.exe. Installed copies update themselves."
