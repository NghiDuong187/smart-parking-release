# PlatformIO la nguon firmware chinh. Mac dinh chi build, khong mo cong COM.
param(
    [switch]$Flash,
    [string]$Port
)

$ErrorActionPreference = 'Stop'
$firmwareDir = Join-Path $PSScriptRoot 'firmware-esp32s3'
$projectConfig = Join-Path $firmwareDir 'platformio.ini'
$buildDir = Join-Path $firmwareDir '.pio\build\esp32s3'
$firmware = Join-Path $buildDir 'firmware.bin'

if ($Flash) {
    if ($Port -notmatch '^COM[0-9]{1,3}$') {
        Write-Error 'Khi nap can chi dinh -Flash -Port COMxx ro rang; khong tu dong chon cong.'
        exit 2
    }
} elseif ($Port) {
    Write-Error 'Co -Port nhung thieu -Flash. Build mac dinh khong can cong COM.'
    exit 2
}

$config = Get-Content -Raw -Path $projectConfig
if ($config -notmatch 'platform\s*=\s*espressif32@6\.9\.0' -or
    $config -notmatch 'board\s*=\s*esp32-s3-n16r8' -or
    $config -notmatch 'board_build\.flash_mode\s*=\s*qio' -or
    $config -notmatch 'board_build\.arduino\.memory_type\s*=\s*qio_opi') {
    Write-Error 'Cau hinh PlatformIO da khac N16R8/QIO/OPI/espressif32@6.9.0; dung de kiem tra.'
    exit 2
}

Write-Host '[BUILD] PlatformIO esp32s3 N16R8, QIO/OPI, espressif32@6.9.0'
& pio run -d $firmwareDir -e esp32s3
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (-not (Test-Path -LiteralPath $firmware -PathType Leaf)) {
    Write-Error 'PlatformIO thanh cong nhung khong tim thay firmware.bin'
    exit 3
}

$sha = (Get-FileHash -Algorithm SHA256 -LiteralPath $firmware).Hash
$buildInfo = Get-Content -Raw (Join-Path $firmwareDir 'include\build_info.h')
$match = [regex]::Match($buildInfo, 'SMART_PARKING_BUILD_ID\s+"([^"]+)"')
if (-not $match.Success) {
    Write-Error 'Khong doc duoc build ID tu include/build_info.h'
    exit 3
}

$manifest = @(
    "build_id=$($match.Groups[1].Value)"
    'environment=esp32s3'
    'platform=espressif32@6.9.0'
    'arduino_core=2.0.17'
    'mcu=ESP32-S3-WROOM-1-N16R8'
    'flash=16MB QIO'
    'psram=8MB OPI'
    "firmware_sha256=$sha"
)
Set-Content -LiteralPath (Join-Path $buildDir 'BUILD_MANIFEST.txt') -Value $manifest -Encoding Ascii
Write-Host "[BUILD] $($match.Groups[1].Value) SHA-256: $sha"
Write-Host "[BUILD] Binary: $firmware"

if ($Flash) {
    Write-Host "[UPLOAD] Chi theo yeu cau nguoi van hanh: $Port"
    & pio run -d $firmwareDir -e esp32s3 -t upload --upload-port $Port
    exit $LASTEXITCODE
}

Write-Host '[DONE] Chi build; khong nap/quet COM. De nap sau khi duoc phep: .\flash_esp32.ps1 -Flash -Port COMxx'
