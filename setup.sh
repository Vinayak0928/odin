#!/usr/bin/env bash
# ==============================================================================
# ODIN — Sovereign AI Workbench for MRPL | Automated Setup (Linux / macOS)
#
# Usage:
#   ./setup.sh                  # Native venv + ChromaDB + DB/RAG init
#   ./setup.sh --docker         # Full Docker Compose build & start
#   ./setup.sh --start          # Setup and start the ODIN backend
#   ./setup.sh --pull-models    # Automatically pull configured OLLAMA_MODEL
#   ./setup.sh --skip-rag       # Skip automatic knowledge_base indexing
# ==============================================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$REPO_DIR"

USE_DOCKER=false
START_APP=false
PULL_MODELS=false
SKIP_RAG=false
PORT="${APP_PORT:-7000}"
BIND_HOST="${APP_BIND:-127.0.0.1}"

for arg in "$@"; do
  case "$arg" in
    --docker) USE_DOCKER=true ;;
    --start) START_APP=true ;;
    --pull-models) PULL_MODELS=true ;;
    --skip-rag) SKIP_RAG=true ;;
    -h|--help)
      sed -n '2,12p' "$0"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

step() { printf '\n==> %s\n' "$1"; }
ok()   { printf '  [ok] %s\n' "$1"; }
warn() { printf '  [warn] %s\n' "$1"; }
fail() { printf '\nERROR: %s\n' "$1" >&2; exit 1; }

get_env_val() {
  local key="$1" default="$2" val=""
  if [ -n "${!key:-}" ]; then
    printf '%s' "${!key}"
    return
  fi
  if [ -f .env ]; then
    val="$(grep -E "^${key}=" .env | tail -n 1 | cut -d= -f2- | tr -d '\r' || true)"
  fi
  printf '%s' "${val:-$default}"
}

echo "=========================================================================="
echo "  ODIN — Sovereign AI Workbench for MRPL | Automated Setup"
echo "=========================================================================="

# 1. Environment file
step "Configuring environment (.env)"
if [ ! -f .env ]; then
  [ -f .env.example ] || fail ".env.example not found."
  cp .env.example .env
  ok "Created .env from .env.example"
else
  ok ".env already exists"
fi

# 2. Check Docker & Ollama
step "Checking container and local LLM runtime"
HAS_DOCKER=false
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  HAS_DOCKER=true
  ok "Docker daemon is installed and running"
else
  warn "Docker is not installed or daemon is not running (optional for native runs)"
fi

HAS_OLLAMA=false
if command -v ollama >/dev/null 2>&1; then
  HAS_OLLAMA=true
  ok "Ollama CLI found: $(command -v ollama)"
  if curl -fsS http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
    ok "Ollama server is reachable at http://127.0.0.1:11434"
  else
    warn "Ollama server is not running; starting 'ollama serve' in background..."
    nohup ollama serve >/tmp/odin-ollama.log 2>&1 &
    sleep 2
  fi
else
  warn "Ollama not found. Install from https://ollama.com/download for local LLM inference."
fi

# 3. Check configured Ollama model (ask before downloading large weights)
DESIRED_MODEL="$(get_env_val OLLAMA_MODEL qwen3.5:9b)"
if [ "$HAS_OLLAMA" = true ]; then
  step "Checking Ollama model ($DESIRED_MODEL)"
  if ollama list 2>/dev/null | awk 'NR>1 {print $1}' | grep -Fxq "$DESIRED_MODEL"; then
    ok "Model '$DESIRED_MODEL' is already installed"
  else
    warn "Model '$DESIRED_MODEL' is not downloaded yet (LLM weights can be several GB)."
    DO_PULL="$PULL_MODELS"
    if [ "$DO_PULL" = false ] && [ -t 0 ]; then
      read -r -p "  Download '$DESIRED_MODEL' via 'ollama pull $DESIRED_MODEL' now? [y/N] " ans
      case "$ans" in
        [Yy]*) DO_PULL=true ;;
      esac
    fi
    if [ "$DO_PULL" = true ]; then
      ollama pull "$DESIRED_MODEL" || warn "Model pull failed; run 'ollama pull $DESIRED_MODEL' later."
    else
      warn "Skipped model download. Run later: ollama pull $DESIRED_MODEL"
    fi
  fi
fi

# 4. Docker mode
if [ "$USE_DOCKER" = true ]; then
  [ "$HAS_DOCKER" = true ] || fail "--docker requested, but Docker is not installed or running."
  step "Building and starting ODIN stack with Docker Compose"
  docker compose up -d --build

  step "Waiting for ODIN backend healthcheck"
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1; then
      ok "ODIN is healthy at http://127.0.0.1:${PORT}"
      break
    fi
    sleep 2
  done

  if [ "$SKIP_RAG" = false ]; then
    step "Initializing MRPL knowledge base inside container"
    docker compose exec -T odysseus python scripts/index_documents.py || warn "Index step skipped; run manually once container is ready."
  fi

  echo ""
  echo "ODIN Docker setup complete! Access UI at http://127.0.0.1:${PORT}"
  exit 0
fi

# 5. Native Python venv setup
step "Locating Python 3.11+"
PY_BIN=""
for cand in python3.12 python3.11 python3.13 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info[:2] >= (3, 11) else 1)' 2>/dev/null; then
      PY_BIN="$(command -v "$cand")"
      break
    fi
  fi
done
[ -n "$PY_BIN" ] || fail "Python 3.11+ is required."
ok "Using Python: $("$PY_BIN" --version) ($PY_BIN)"

if [ ! -x ./venv/bin/python ]; then
  step "Creating virtual environment (venv)"
  "$PY_BIN" -m venv venv
else
  ok "Virtual environment already exists"
fi

step "Installing Python dependencies"
./venv/bin/python -m pip install --upgrade pip --quiet
./venv/bin/python -m pip install -r requirements.txt

if [ "$HAS_DOCKER" = false ] && [ ! -x ./venv/bin/chroma ]; then
  step "Installing native ChromaDB server package (Docker not active)"
  ./venv/bin/python -m pip install chromadb
fi

# 6. Start ChromaDB
CHROMA_PORT="$(get_env_val CHROMADB_PORT 8100)"
CHROMA_HOST="$(get_env_val CHROMADB_HOST localhost)"
if [ "$CHROMA_HOST" = "localhost" ] || [ "$CHROMA_HOST" = "127.0.0.1" ]; then
  if (exec 3<>"/dev/tcp/127.0.0.1/${CHROMA_PORT}") 2>/dev/null; then
    ok "ChromaDB is already listening on port $CHROMA_PORT"
  elif [ "$HAS_DOCKER" = true ]; then
    step "Starting ChromaDB container on port $CHROMA_PORT"
    docker compose -f docker-compose.chroma.yml up -d
    sleep 3
  elif [ -x ./venv/bin/chroma ]; then
    step "Starting local ChromaDB server on port $CHROMA_PORT"
    mkdir -p data/chroma logs
    nohup ./venv/bin/chroma run --host 127.0.0.1 --port "$CHROMA_PORT" --path "$REPO_DIR/data/chroma" >logs/chromadb.log 2>&1 &
    sleep 3
  else
    warn "ChromaDB CLI not found; skipping ChromaDB startup."
  fi
fi

# 7. Run setup.py
step "Initializing ODIN directories, SQLite database, and admin account"
SETUP_ARGS=()
[ "$SKIP_RAG" = false ] && SETUP_ARGS+=(--init-rag)
./venv/bin/python setup.py "${SETUP_ARGS[@]}"

echo ""
echo "=========================================================================="
echo "  ODIN Setup Complete!"
echo "  Start ODIN:  ./venv/bin/python -m uvicorn app:app --host $BIND_HOST --port $PORT"
echo "  Web UI:      http://${BIND_HOST}:${PORT}"
echo "=========================================================================="

if [ "$START_APP" = true ]; then
  step "Starting ODIN backend on http://${BIND_HOST}:${PORT}"
  export APP_PORT="$PORT"
  exec ./venv/bin/python -m uvicorn app:app --host "$BIND_HOST" --port "$PORT"
fi
