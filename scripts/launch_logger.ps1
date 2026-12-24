param(
    [switch]$NoPause,
    [switch]$NoOpen,
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvScripts = Join-Path $ProjectRoot "logger\.venv\Scripts"
$PythonW = Join-Path $VenvScripts "pythonw.exe"
$PythonExe = Join-Path $VenvScripts "python.exe"
$LoggerScript = Join-Path $ProjectRoot "logger\marta_logger.py"
$DashboardScript = Join-Path $ProjectRoot "logger\dashboard.py"
$StatusScript = Join-Path $ProjectRoot "logger\check_status.py"
$LogFile = Join-Path $ProjectRoot "logs\logger.log"
$DashboardLog = Join-Path $ProjectRoot "logs\dashboard.log"
$DashboardUrl = "http://127.0.0.1:$Port/"
$HealthUrl = "http://127.0.0.1:$Port/api/health"

function Get-RunningScriptProcesses {
    param([string]$ScriptPath, [string]$FallbackName)
    $escaped = [regex]::Escape($ScriptPath)
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction Stop |
        Where-Object {
            $_.CommandLine -and (
                $_.CommandLine -match $escaped -or
                $_.CommandLine -like "*$FallbackName*"
            )
        }
}

function Test-DashboardHealthy {
    try {
        $resp = Invoke-RestMethod -Uri $HealthUrl -TimeoutSec 2 -ErrorAction Stop
        return ($resp.ok -eq $true)
    } catch {
        return $false
    }
}

Write-Host ""
Write-Host "=========================================================" -ForegroundColor Cyan
Write-Host "  MARTA GTFS-RT Logger & Audit UI - Standalone Launcher" -ForegroundColor Cyan
Write-Host "=========================================================" -ForegroundColor Cyan
Write-Host "Project: $ProjectRoot"
Write-Host ""

foreach ($required in @($PythonW, $PythonExe, $LoggerScript, $DashboardScript)) {
    if (-not (Test-Path -LiteralPath $required)) {
        Write-Host "[ERROR] Missing required file: $required" -ForegroundColor Red
        if (-not $NoPause) {
            [void](Read-Host "`nPress Enter to close")
        }
        exit 1
    }
}

# 1. Ensure logger is running (no duplicates)
$existingLogger = @(Get-RunningScriptProcesses -ScriptPath $LoggerScript -FallbackName "marta_logger.py")
if ($existingLogger.Count -gt 0) {
    Write-Host "[OK] MARTA Logger is ALREADY running. No duplicate started." -ForegroundColor Green
    $existingLogger | Select-Object ProcessId, Name, CreationDate | Format-Table -AutoSize
} else {
    Write-Host "Starting MARTA Logger hidden in the background..." -ForegroundColor Yellow
    $quotedLogger = '"' + $LoggerScript + '"'
    Start-Process -FilePath $PythonW -ArgumentList $quotedLogger -WorkingDirectory $ProjectRoot -WindowStyle Hidden | Out-Null

    Start-Sleep -Seconds 3
    $startedLogger = @(Get-RunningScriptProcesses -ScriptPath $LoggerScript -FallbackName "marta_logger.py")
    if ($startedLogger.Count -gt 0) {
        Write-Host "[OK] MARTA Logger started successfully!" -ForegroundColor Green
        $startedLogger | Select-Object ProcessId, Name, CreationDate | Format-Table -AutoSize
    } else {
        Write-Host "[ERROR] Logger process did not stay running." -ForegroundColor Red
        if (Test-Path -LiteralPath $LogFile) {
            Write-Host "`nLast log lines:" -ForegroundColor Yellow
            Get-Content -LiteralPath $LogFile -Tail 10
        }
        if (-not $NoPause) {
            [void](Read-Host "`nPress Enter to close")
        }
        exit 1
    }
}

# 2. Ensure dashboard UI server is running independently (no duplicates)
if (Test-DashboardHealthy) {
    $existingDash = @(Get-RunningScriptProcesses -ScriptPath $DashboardScript -FallbackName "dashboard.py")
    Write-Host "[OK] Dashboard UI server is ALREADY running at $DashboardUrl" -ForegroundColor Green
    if ($existingDash.Count -gt 0) {
        $existingDash | Select-Object ProcessId, Name, CreationDate | Format-Table -AutoSize
    }
} else {
    Write-Host "Starting Dashboard UI server hidden in the background ($DashboardUrl)..." -ForegroundColor Yellow
    $dashArgs = '"' + $DashboardScript + '" --host 127.0.0.1 --port ' + $Port
    Start-Process -FilePath $PythonW -ArgumentList $dashArgs -WorkingDirectory $ProjectRoot -WindowStyle Hidden | Out-Null

    $healthy = $false
    for ($i = 0; $i -lt 15; $i++) {
        Start-Sleep -Milliseconds 400
        if (Test-DashboardHealthy) {
            $healthy = $true
            break
        }
    }

    if ($healthy) {
        $startedDash = @(Get-RunningScriptProcesses -ScriptPath $DashboardScript -FallbackName "dashboard.py")
        Write-Host "[OK] Dashboard UI server started successfully at $DashboardUrl" -ForegroundColor Green
        if ($startedDash.Count -gt 0) {
            $startedDash | Select-Object ProcessId, Name, CreationDate | Format-Table -AutoSize
        }
    } else {
        Write-Host "[ERROR] Dashboard UI server did not respond at $HealthUrl" -ForegroundColor Red
        if (Test-Path -LiteralPath $DashboardLog) {
            Write-Host "`nLast dashboard log lines:" -ForegroundColor Yellow
            Get-Content -LiteralPath $DashboardLog -Tail 10
        }
        if (-not $NoPause) {
            [void](Read-Host "`nPress Enter to close")
        }
        exit 1
    }
}

# 3. Open the UI in the default browser
if (-not $NoOpen) {
    Write-Host "Opening $DashboardUrl in your default browser..." -ForegroundColor Cyan
    Start-Process $DashboardUrl | Out-Null
}

Write-Host ""
if (Test-Path -LiteralPath $StatusScript) {
    Write-Host "Current Status:" -ForegroundColor Cyan
    & $PythonExe $StatusScript
    Write-Host ""
}

if (Test-Path -LiteralPath $LogFile) {
    Write-Host "Latest Log Lines:" -ForegroundColor Cyan
    Get-Content -LiteralPath $LogFile -Tail 5
    Write-Host ""
}

Write-Host "Dashboard URL: $DashboardUrl" -ForegroundColor Green
Write-Host "Note: Closing this window will NOT stop the logger or the dashboard UI." -ForegroundColor DarkGray
Write-Host "Everything runs purely with local Python + PowerShell (no AI required)." -ForegroundColor DarkGray

if (-not $NoPause) {
    [void](Read-Host "`nPress Enter to close")
}
