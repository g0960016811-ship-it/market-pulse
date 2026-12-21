# MarketPulse 脈動行情啟動腳本
$ErrorActionPreference = "Stop"
$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $ProjectDir

$Port = 8000
if (Test-Path ".env") {
    Get-Content ".env" -Encoding UTF8 | ForEach-Object {
        if ($_ -match "^PORT=(\d+)$") { $Port = [int]$matches[1] }
    }
}

$VenvPython = Join-Path $ProjectDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    Write-Host "建立虛擬環境並安裝套件中..." -ForegroundColor Yellow
    python -m venv .venv
    & $VenvPython -m pip install -r requirements.txt
}

$LanIp = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
    $_.IPAddress -notmatch "^127\." -and $_.IPAddress -notmatch "^169\.254\." -and $_.InterfaceAlias -notmatch "Loopback"
} | Select-Object -First 1 -ExpandProperty IPAddress)

Write-Host ""
Write-Host "=========================================" -ForegroundColor Cyan
Write-Host "  MarketPulse 脈動行情 啟動中" -ForegroundColor Cyan
Write-Host "  本機網址: http://127.0.0.1:$Port" -ForegroundColor Green
if ($LanIp) {
    Write-Host "  手機網址 (同 Wi-Fi): http://${LanIp}:$Port" -ForegroundColor Green
}
Write-Host "  按 Ctrl+C 停止服務" -ForegroundColor DarkGray
Write-Host "=========================================" -ForegroundColor Cyan
Write-Host ""

& $VenvPython -m uvicorn app.main:app --host 0.0.0.0 --port $Port
