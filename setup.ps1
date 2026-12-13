#Requires -Version 5.1
<#
.SYNOPSIS
    Automated setup script for ODIN — Sovereign AI Workbench for MRPL (Windows).
.DESCRIPTION
    Supports both Native (venv + local ChromaDB/Docker ChromaDB + Ollama) and
    full Docker Compose deployments:
      1. Checks Python 3.11+ (or Docker when -Docker is used).
      2. Creates venv and installs requirements.txt (+ chromadb for native server).
      3. Copies .env.example to .env if missing.
      4. Checks Docker and Ollama availability; starts Ollama if installed.
      5. Checks configured Ollama model availability and asks before downloading.
      6. Starts ChromaDB (Docker or native) and initializes DB + MRPL RAG index.
      7. Optionally starts ODIN (-Start).
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\setup.ps1
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Docker -Start
    powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Start -PullModels
#>
param(
    [switch]$Docker,
    [switch]$Start,
    [switch]$PullModels,
    [switch]$SkipRagIndex,
    [int]$Port = 7000,
    [string]$BindHost = "127.0.0.1"
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Write-Step($msg) { Write-Host ""; Write-Host ("==> " + $msg) -ForegroundColor Cyan }
function Write-Ok($msg)   { Write-Host ("  [ok] " + $msg) -ForegroundColor Green }
function Write-Warn($msg) { Write-Host ("  [warn] " + $msg) -ForegroundColor Yellow }
function Fail($msg) {
    Write-Host ""
    Write-Host ("ERROR: " + $msg) -ForegroundColor Red
    exit 1
}

function Get-EnvValue([string]$Key, [string]$DefaultValue = "") {
    $envVal = [Environment]::GetEnvironmentVariable($Key)
    if ($envVal) { return $envVal }
    $envPath = Join-Path $PSScriptRoot ".env"
    if (Test-Path $envPath) {
        foreach ($line in (Get-Content $envPath -Encoding UTF8)) {
            $trimmed = $line.Trim()
            if (-not $trimmed -or $trimmed.StartsWith("#")) { continue }
            $parts = $trimmed -split "=", 2
            if ($parts.Length -eq 2 -and $parts[0].Trim() -eq $Key) {
                $val = $parts[1].Trim()
                if ($val) { return $val }
            }
        }
    }
    return $DefaultValue
}

Write-Host "==========================================================================" -ForegroundColor Cyan
Write-Host "  ODIN — Sovereign AI Workbench for MRPL | Automated Setup (Windows)" -ForegroundColor Cyan
Write-Host "==========================================================================" -ForegroundColor Cyan

# 1. Ensure .env exists
Write-Step "Configuring environment (.env)"
if (-not (Test-Path ".env")) {
    if (Test-Path ".env.example") {
        Copy-Item ".env.example" ".env"
        Write-Ok "Created .env from .env.example"
    } else {
        Fail ".env.example not found in repository root."
    }
} else {
    Write-Ok ".env already exists"
}

# 2. Check Docker & Ollama
Write-Step "Checking container and local LLM runtime"
$hasDocker = $false
$dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
if ($dockerCmd) {
    try {
        docker info 2>&1 | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $hasDocker = $true
            Write-Ok "Docker daemon is installed and running"
        } else {
            Write-Warn "Docker CLI found, but Docker daemon is not running"
        }
    } catch {
        Write-Warn "Docker daemon is not running"
    }
} else {
    Write-Warn "Docker not found (optional unless running containerized mode)"
}

$hasOllama = $false
$ollamaCmd = Get-Command ollama -ErrorAction SilentlyContinue
if ($ollamaCmd) {
    $hasOllama = $true
    Write-Ok "Ollama CLI found: $($ollamaCmd.Source)"
    try {
        $null = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 2 -ErrorAction Stop
        Write-Ok "Ollama server is reachable at http://127.0.0.1:11434"
    } catch {
        Write-Warn "Ollama server is not running; attempting to start 'ollama serve' in background..."
        try {
            Start-Process -FilePath $ollamaCmd.Source -ArgumentList "serve" -WindowStyle Hidden
            Start-Sleep -Seconds 3
        } catch {
            Write-Warn "Could not auto-start Ollama. Please launch Ollama manually."
        }
    }
} else {
    Write-Warn "Ollama not found. Install from https://ollama.com/download for local LLM inference."
}

# 3. Check configured Ollama model (never download large models without consent)
$desiredModel = Get-EnvValue "OLLAMA_MODEL" "qwen3.5:9b"
if ($hasOllama) {
    Write-Step "Checking Ollama model ($desiredModel)"
    try {
        $tagsResp = Invoke-RestMethod -Uri "http://127.0.0.1:11434/api/tags" -TimeoutSec 3 -ErrorAction Stop
        $installedModels = @($tagsResp.models | ForEach-Object { $_.name })
        if ($installedModels -contains $desiredModel) {
            Write-Ok "Model '$desiredModel' is already installed"
        } else {
            Write-Warn "Model '$desiredModel' is not downloaded yet (LLM weights can be several GB)."
            $shouldPull = $PullModels
            if (-not $shouldPull) {
                $ans = Read-Host "  Download '$desiredModel' via 'ollama pull $desiredModel' now? [y/N]"
                $shouldPull = ($ans -match "^[Yy]")
            }
            if ($shouldPull) {
                Write-Host "  Pulling $desiredModel..." -ForegroundColor Yellow
                & ollama pull $desiredModel
                if ($LASTEXITCODE -eq 0) {
                    Write-Ok "Model '$desiredModel' downloaded successfully"
                } else {
                    Write-Warn "Model pull failed. You can pull manually later: ollama pull $desiredModel"
                }
            } else {
                Write-Warn "Skipped model download. Run later: ollama pull $desiredModel"
            }
        }
    } catch {
        Write-Warn "Could not query Ollama models at http://127.0.0.1:11434/api/tags"
    }
}

# 4. Docker deployment path
if ($Docker) {
    if (-not $hasDocker) {
        Fail "Docker mode requested (-Docker), but Docker is not installed or running."
    }
    Write-Step "Building and starting ODIN stack with Docker Compose"
    docker compose up -d --build
    if ($LASTEXITCODE -ne 0) { Fail "docker compose up failed." }

    Write-Step "Waiting for ODIN backend healthcheck..."
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        try {
            $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/health" -TimeoutSec 2 -ErrorAction Stop
            if ($resp.status -eq "healthy") {
                $ready = $true
                break
            }
        } catch {
            Start-Sleep -Seconds 2
        }
    }
    if ($ready) {
        Write-Ok "ODIN is healthy at http://127.0.0.1:$Port"
    } else {
        Write-Warn "Containers started, still initializing. Check logs: docker compose logs -f odin"
    }

    if (-not $SkipRagIndex) {
        Write-Step "Initializing company knowledge base inside container"
        docker compose exec -T odin python scripts/index_documents.py
        if ($LASTEXITCODE -ne 0) { Fail "Knowledge base indexing failed." }
    }

    Write-Host ""
    Write-Host "ODIN Docker setup complete! Access UI at http://127.0.0.1:$Port" -ForegroundColor Green
    exit 0
}

# 5. Native Python deployment path
Write-Step "Locating Python 3.11+"
$pyExe = $null
$pyArgs = @()
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    foreach ($v in @("-3.12", "-3.11", "-3.13", "-3.14", "")) {
        $argsList = if ($v) { @($v) } else { @() }
        try {
            $ver = (& $pyLauncher.Source @argsList -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null).Trim()
            if ($ver -and ([version]$ver -ge [version]"3.11")) {
                $pyExe = $pyLauncher.Source
                $pyArgs = $argsList
                break
            }
        } catch {}
    }
}
if (-not $pyExe) {
    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($pythonCmd) {
        try {
            $ver = (& $pythonCmd.Source -c "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')" 2>$null).Trim()
            if ($ver -and ([version]$ver -ge [version]"3.11")) {
                $pyExe = $pythonCmd.Source
            }
        } catch {}
    }
}
if (-not $pyExe) {
    Fail "Python 3.11+ is required. Install Python 3.11 or 3.12 from https://www.python.org/downloads/."
}
Write-Ok "Using Python via $pyExe $($pyArgs -join ' ')"

$venvPy = Join-Path $PSScriptRoot "venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Step "Creating virtual environment (venv)"
    & $pyExe @pyArgs -m venv venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $venvPy)) { Fail "Failed to create venv." }
} else {
    Write-Ok "Virtual environment already exists"
}

Write-Step "Installing Python dependencies"
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { Fail "Failed to install requirements.txt." }

$chromaExe = Join-Path $PSScriptRoot "venv\Scripts\chroma.exe"
if (-not $hasDocker -and -not (Test-Path $chromaExe)) {
    Write-Step "Installing native ChromaDB server package (Docker not active)"
    & $venvPy -m pip install chromadb
}

# 6. Start ChromaDB
$chromaPort = [int](Get-EnvValue "CHROMADB_PORT" "8100")
$chromaHost = Get-EnvValue "CHROMADB_HOST" "localhost"
if ($chromaHost -in @("localhost", "127.0.0.1")) {
    $listening = Get-NetTCPConnection -LocalPort $chromaPort -ErrorAction SilentlyContinue | Where-Object { $_.State -eq "Listen" }
    if (-not $listening) {
        Write-Step "Starting ChromaDB on port $chromaPort"
        if ($hasDocker) {
            docker compose -f docker-compose.chroma.yml up -d
        } elseif (Test-Path $chromaExe) {
            $chromaData = Join-Path $PSScriptRoot "data\chroma"
            New-Item -ItemType Directory -Path $chromaData -Force | Out-Null
            Start-Process -FilePath $chromaExe -ArgumentList "run", "--host", "127.0.0.1", "--path", "`"$chromaData`"", "--port", "$chromaPort" -WindowStyle Hidden
        } else {
            Write-Warn "ChromaDB CLI not available; skipping ChromaDB startup."
        }
        for ($i = 0; $i -lt 30; $i++) {
            Start-Sleep -Milliseconds 500
            $listening = Get-NetTCPConnection -LocalPort $chromaPort -ErrorAction SilentlyContinue | Where-Object { $_.State -eq "Listen" }
            if ($listening) {
                Write-Ok "ChromaDB is ready on port $chromaPort"
                break
            }
        }
    } else {
        Write-Ok "ChromaDB is already listening on port $chromaPort"
    }
}

# 7. Run setup.py (database, directories, admin account, optional RAG init)
Write-Step "Initializing ODIN directories, SQLite database, and admin account"
$setupArgs = @("setup.py")
if (-not $SkipRagIndex) { $setupArgs += "--init-rag" }
& $venvPy @setupArgs
if ($LASTEXITCODE -ne 0) { Fail "setup.py failed." }

Write-Host ""
Write-Host "==========================================================================" -ForegroundColor Green
Write-Host "  ODIN Setup Complete!" -ForegroundColor Green
Write-Host "  Start ODIN:  .\venv\Scripts\python.exe -m uvicorn app:app --host $BindHost --port $Port" -ForegroundColor Cyan
Write-Host "  Or run:      powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1" -ForegroundColor Cyan
Write-Host "  Web UI:      http://$BindHost`:$Port" -ForegroundColor Cyan
Write-Host "==========================================================================" -ForegroundColor Green

if ($Start) {
    Write-Step "Starting ODIN backend on http://$BindHost`:$Port"
    $env:APP_PORT = "$Port"
    & $venvPy -m uvicorn app:app --host $BindHost --port $Port
}
