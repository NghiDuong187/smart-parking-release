# Bien dich sketch Arduino ESP32-S3 core 2.0.17 trong thu muc tam rieng.
# Khong upload, khong mo COM va khong thay doi core Arduino IDE toan cuc.
param([string]$ArduinoCli)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$work = Join-Path $root 'test-tmp\arduino-cli-core2017'
$config = Join-Path $work 'arduino-cli.yaml'
$build = Join-Path $work 'build'
$sketch = Join-Path $root 'firmware-arduino-ide\smart_parking_esp32s3'
$libraries = Join-Path $root 'firmware-esp32s3\.pio\libdeps\esp32s3'

if (-not $ArduinoCli) {
    $found = Get-Command arduino-cli -ErrorAction SilentlyContinue
    if ($found) {
        $ArduinoCli = $found.Source
    } else {
        $ArduinoCli = 'C:\Program Files\Arduino IDE\resources\app\lib\backend\resources\arduino-cli.exe'
    }
}
if (-not (Test-Path -LiteralPath $ArduinoCli -PathType Leaf)) {
    throw "Khong tim thay arduino-cli: $ArduinoCli"
}

$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    $python = (Get-Command python -ErrorAction Stop).Source
}
& $python (Join-Path $root 'tools\sync_arduino_firmware.py') --check
if ($LASTEXITCODE -ne 0) { throw 'Sketch Arduino chua dong bo voi firmware chinh' }

foreach ($name in @('LiquidCrystal_I2C', 'WebSockets', 'ArduinoJson', 'MFRC522', 'ESP32Servo')) {
    if (-not (Test-Path (Join-Path $libraries $name) -PathType Container)) {
        throw "Thieu thu vien $name trong PlatformIO. Chay .\flash_esp32.ps1 de tai lib_deps truoc."
    }
}

New-Item -ItemType Directory -Path $work -Force | Out-Null
if (-not (Test-Path -LiteralPath $config -PathType Leaf)) {
    $yamlPath = $work.Replace('\', '/')
    @"
directories:
  data: $yamlPath/data
  downloads: $yamlPath/downloads
  user: $yamlPath/sketchbook
board_manager:
  additional_urls:
    - https://espressif.github.io/arduino-esp32/package_esp32_index.json
"@ | Set-Content -Path $config -Encoding UTF8
}

$installed = & $ArduinoCli core list --config-file $config
if ($LASTEXITCODE -ne 0) { throw 'Khong doc duoc danh sach Arduino core' }
if (($installed -join "`n") -notmatch '(?m)^esp32:esp32\s+2\.0\.17\s') {
    & $ArduinoCli core update-index --config-file $config
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $ArduinoCli core install 'esp32:esp32@2.0.17' --config-file $config
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$fqbn = 'esp32:esp32:esp32s3:USBMode=hwcdc,CDCOnBoot=cdc,FlashSize=16M,PartitionScheme=app3M_fat9M_16MB,PSRAM=opi,FlashMode=qio'
& $ArduinoCli compile --config-file $config --fqbn $fqbn --build-path $build `
    --library (Join-Path $libraries 'LiquidCrystal_I2C') `
    --library (Join-Path $libraries 'WebSockets') `
    --library (Join-Path $libraries 'ArduinoJson') `
    --library (Join-Path $libraries 'MFRC522') `
    --library (Join-Path $libraries 'ESP32Servo') $sketch
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Host '[ARDUINO] Core 2.0.17; ESP32-S3 16MB QIO / 8MB OPI; USB CDC on boot'
Write-Host "[ARDUINO] Build path: $build"
Write-Host '[ARDUINO] Chi bien dich; khong upload/ket noi COM'
