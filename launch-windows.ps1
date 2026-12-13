#Requires -Version 5.1
<#
  Odin - native Windows launcher (no Docker).

  One command to: create a virtualenv, install dependencies, run first-time
  setup (prints an admin password on first run), and start the server.
  Safe to re-run - it skips whatever already exists.

  Usage:
    powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1
    powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1 -Port 7000 -BindHost 127.0.0.1

  Tip: bind 127.0.0.1 (default) for local-only use. Use 0.0.0.0 only when you
  intentionally want other devices on your LAN to reach it.
#>
param(
    [int]$Port = 7000,
    [string]$BindHost = "127.0.0.1"
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Write-Step($msg) { Write-Host ""; Write-Host ("==> " + $msg) -ForegroundColor Cyan }
function Fail($msg) {
    Write-Host ""
    Write-Host ("ERROR: " + $msg) -ForegroundColor Red
    Write-Host ""
    Read-Host "Press Enter to exit"
    exit 1
}

function Test-WindowsBashStub($path) {
    if (-not $path) { return $false }
    $lowered = $path.ToLowerInvariant()
    foreach ($stub in @("system32\bash.exe", "sysnative\bash.exe", "windowsapps\bash.exe")) {
        if ($lowered.Contains($stub)) { return $true }
    }
    return $false
}

function Find-GitBash {
    $cmd = Get-Command bash -ErrorAction SilentlyContinue
    if ($cmd -and -not (Test-WindowsBashStub $cmd.Source)) { return $cmd.Source }

    $roots = @()
    foreach ($name in @("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)", "LocalAppData")) {
        $base = [Environment]::GetEnvironmentVariable($name)
        if ($base) {
            $roots += (Join-Path $base "Git")
            if ($name -eq "LocalAppData") { $roots += (Join-Path $base "Programs\Git") }
        }
    }
    $roots += @("C:\Program Files\Git", "C:\Program Files (x86)\Git")

    foreach ($root in ($roots | Select-Object -Unique)) {
        foreach ($relative in @("bin\bash.exe", "usr\bin\bash.exe")) {
            $candidate = Join-Path $root $relative
            if (Test-Path $candidate) { return $candidate }
        }
    }
    return $null
}

# 1. Locate a Python interpreter (3.11+ required)
Write-Step "Checking for Python"
function Get-PythonVersionText($launcher, $launcherArgs) {
    try {
        return (& $launcher @launcherArgs -c "import sys; print('.'.join(map(str, sys.version_info[:3])))" 2>$null).Trim()
    } catch {
        return $null
    }
}

$pyExe = $null
$pyArgs = @()
$pyVersion = $null

$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    foreach ($v in @("-3.14", "-3.13", "-3.12", "-3.11", "")) {
        $argsList = if ($v) { @($v) } else { @() }
        $ver = Get-PythonVersionText $pyLauncher.Source $argsList
        if ($ver) {
            $versionParts = $ver.Split('.')
            $major = [int]$versionParts[0]
            $minor = [int]$versionParts[1]
            if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                $pyExe = $pyLauncher.Source
                $pyArgs = $argsList
                $pyVersion = $ver
                break
            }
        }
    }
}

if (-not $pyExe) {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        $ver = Get-PythonVersionText $pythonCmd.Source @()
        if ($ver) {
            $versionParts = $ver.Split('.')
            $major = [int]$versionParts[0]
            $minor = [int]$versionParts[1]
            if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 11)) {
                $pyExe = $pythonCmd.Source
                $pyVersion = $ver
            }
        }
    }
}

if (-not $pyExe) {
    Fail "Couldn't find Python 3.11+ for Windows setup. Install Python 3.11+ (or open the Python launcher with 'py') from https://www.python.org/downloads/, then re-run this script."
}
$pythonLabel = ("Using Python {0}: {1} {2}" -f $pyVersion, $pyExe, ($pyArgs -join ' ')).TrimEnd()
Write-Host $pythonLabel

# 2. Create the virtualenv if missing or if existing venv is broken/stale
$venvPy = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
$venvValid = $false
if (Test-Path $venvPy) {
    try {
        $testOut = (& $venvPy -c "import sys; print('ok')" 2>$null).Trim()
        if ($testOut -eq "ok") { $venvValid = $true }
    } catch {
        $venvValid = $false
    }
}

if (-not $venvValid) {
    if (Test-Path (Join-Path $PSScriptRoot "venv")) {
        Write-Host "Existing venv has invalid paths from another machine or is broken. Re-creating..." -ForegroundColor Yellow
        Remove-Item -Recurse -Force (Join-Path $PSScriptRoot "venv") -ErrorAction SilentlyContinue
    }
    Write-Step "Creating virtual environment (venv)"
    & $pyExe @pyArgs -m venv venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) { Fail "Failed to create the virtual environment." }
} else {
    Write-Host "venv already exists and is functional - skipping creation."
}

# 3. Install / update dependencies
Write-Step "Installing dependencies (first run can take a few minutes)"
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { Fail "Dependency install failed. Scroll up for the pip error." }

# 4. First-time setup (creates data dirs, DB, .env, admin user)
Write-Step "Running first-time setup"
& $venvPy setup.py
if ($LASTEXITCODE -ne 0) { Fail "setup.py failed." }

# 5. Friendly note about Git Bash (full Cookbook / agent-shell parity)
if (-not (Find-GitBash)) {
    Write-Host ""
    Write-Host "NOTE: Git Bash (bash.exe) was not found on PATH." -ForegroundColor Yellow
    Write-Host "      The core app works without it. For full Cookbook background" -ForegroundColor Yellow
    Write-Host "      downloads and the agent shell tool, install Git for Windows:" -ForegroundColor Yellow
    Write-Host "      https://git-scm.com/download/win" -ForegroundColor Yellow
}

# 6. Point CUDA_PATH at a real CUDA toolkit so GPU llama-cpp-python can import.
$cudaBase = "C:\Program Files\NVIDIA GPU Computing Toolkit\CUDA"
if (Test-Path $cudaBase) {
    $cudaBest = Get-ChildItem $cudaBase -Directory -ErrorAction SilentlyContinue |
        Where-Object { Test-Path (Join-Path $_.FullName "bin") } |
        Sort-Object { try { [version]($_.Name -replace "^v", "") } catch { [version]"0.0" } } -Descending |
        Select-Object -First 1
    if ($cudaBest) {
        $env:CUDA_PATH = $cudaBest.FullName
        Write-Host ("Using CUDA_PATH = " + $cudaBest.FullName) -ForegroundColor Cyan
    }
}

# 7. Check ChromaDB service (default port 8100 unless CHROMADB_PORT is set)
$chromaPort = if ($env:CHROMADB_PORT) { [int]$env:CHROMADB_PORT } else { 8100 }
$chromaHost = if ($env:CHROMADB_HOST) { $env:CHROMADB_HOST } else { "127.0.0.1" }
if ($chromaHost -in @("localhost", "127.0.0.1")) {
    $chromaListening = Get-NetTCPConnection -LocalPort $chromaPort -ErrorAction SilentlyContinue | Where-Object { $_.State -eq "Listen" }
    if (-not $chromaListening) {
        Write-Step "Starting ChromaDB service on port $chromaPort"
        $runChromaPs1 = Join-Path $PSScriptRoot "run-chromadb.ps1"
        $chromaExe = Join-Path $PSScriptRoot "venv\Scripts\chroma.exe"
        if (Test-Path $runChromaPs1) {
            Start-Process -FilePath "powershell" -ArgumentList "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $runChromaPs1 -WindowStyle Minimized
            Start-Sleep -Seconds 3
        } elseif (Test-Path $chromaExe) {
            $chromaData = Join-Path $PSScriptRoot "data\chroma"
            New-Item -ItemType Directory -Path $chromaData -Force | Out-Null
            Start-Process -FilePath $chromaExe -ArgumentList "run", "--host", "127.0.0.1", "--path", "`"$chromaData`"", "--port", "$chromaPort" -WindowStyle Hidden
            Start-Sleep -Seconds 5
        } else {
            Write-Host "NOTE: ChromaDB is not running on port $chromaPort. Start Docker ChromaDB or install chromadb for RAG." -ForegroundColor Yellow
        }
    } else {
        Write-Host ("ChromaDB already listening on port {0}." -f $chromaPort) -ForegroundColor Green
    }
}

# 8. Port check & graceful cleanup of previous run
$existingConn = Get-NetTCPConnection -LocalPort $Port -ErrorAction SilentlyContinue | Where-Object { $_.State -eq "Listen" }
if ($existingConn) {
    Write-Host ("Port {0} is currently occupied by PID {1}. Releasing port..." -f $Port, $existingConn.OwningProcess) -ForegroundColor Yellow
    Stop-Process -Id $existingConn.OwningProcess -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 800
}

# 9. Start the server (use `python -m uvicorn` - bare `uvicorn` may not be on PATH)
$env:APP_PORT = $Port
Write-Step ("Starting ODIN - MRPL Sovereign AI Workbench at http://{0}:{1}" -f $BindHost, $Port)
Write-Host "==========================================================================" -ForegroundColor Green
Write-Host " [SIH26117] ODIN Sovereign On-Premise Agentic AI Workbench" -ForegroundColor Green
Write-Host " Web Interface:  http://127.0.0.1:$Port" -ForegroundColor Cyan
Write-Host " Auth:           Log in with the admin credentials created by setup.py" -ForegroundColor Yellow
Write-Host " Merkle Audit:   data/audit_trail.jsonl (Active SHA-256 Chaining)" -ForegroundColor Magenta
Write-Host "==========================================================================" -ForegroundColor Green
Write-Host "Press Ctrl+C to stop."
Write-Host ""
& $venvPy -m uvicorn app:app --host $BindHost --port $Port

