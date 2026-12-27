# Đóng gói launcher thành SmartParking.exe (ở thư mục gốc dự án) và tạo shortcut Desktop.
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
$venv = Join-Path $PSScriptRoot ".build-venv"
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    & "$root\.venv\Scripts\python.exe" -m venv $venv
}
& "$venv\Scripts\python.exe" -m pip install -q -r "$PSScriptRoot\requirements.txt"
& "$venv\Scripts\pyinstaller.exe" --noconfirm --onefile --windowed --name SmartParking `
    --distpath "$root" --workpath "$PSScriptRoot\build" --specpath "$PSScriptRoot\build" `
    "$PSScriptRoot\smart_parking_app.py"
$shell = New-Object -ComObject WScript.Shell
$lnk = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath("Desktop")) "Smart Parking.lnk"))
$lnk.TargetPath = Join-Path $root "SmartParking.exe"
$lnk.WorkingDirectory = $root
$lnk.Save()
Write-Host "Đã tạo $root\SmartParking.exe và shortcut Desktop."
