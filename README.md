# ODIN — Sovereign AI Workbench for MRPL (SIH26117)

**Organization:** Mangalore Refinery and Petrochemicals Limited (MRPL) — Ministry of Petroleum & Natural Gas (MoPNG)  
**Repository:** [https://github.com/kartik5858/odin](https://github.com/kartik5858/odin)  
**License:** [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE)

---

## 1. Introduction & Key Features

Refinery operations in Public Sector Undertakings (PSUs) like **MRPL** require strict data confidentiality, operational safety, and statutory compliance (OISD, IBR, CCOE, ASME, API). Sending proprietary crude assays, P&ID schematics, turnaround schedules, or equipment inspection logs to external cloud LLMs creates unacceptable data leakage risks.

**ODIN** is a **100% local-first, privacy-focused, air-gapped industrial AI workbench** powered exclusively by open-weight LLMs (via Ollama, vLLM, or llama.cpp) and local vector retrieval (ChromaDB + FastEmbed).

### Core Capabilities
- **Hybrid RAG over Company & Engineering Knowledge Bases:** Combines dense semantic embeddings (local FastEmbed ONNX or Ollama HTTP embeddings) with keyword scoring over structured datasets (`data/knowledge_base/mrpl_refinery_300page_corpus.json`), shared company documents uploaded via **Settings → Knowledge Base** (`.pdf` with page citations, `.docx`/`.pptx`/`.xlsx` via optional `markitdown`, `.csv`/`.json` row-by-row indexing, `.md`, `.txt`), and per-user personal RAG uploads.
- **Departmental Vault & Clearance Enforcement in RAG:** `DEPARTMENT_PERMISSIONS` (`allowed_vaults` and `CLEARANCE_LEVELS`: `UNCLASSIFIED`, `CONFIDENTIAL_INTERNAL`, `RESTRICTED_ENGINEERING`, `SECRET_EXECUTIVE`) filter both agent tools and retrieved Company Knowledge Base chunks per employee.
- **Employee Onboarding & Access Control:** Multi-user auth with TOTP 2FA, admin-issued **Invite Links** (pre-assigned department and clearance), and **forced password change on first login** (`must_change_password`), keeping open signup disabled by default.
- **Industrial Engineering Calculation Engines:**
  - **API 510 Pressure Vessel Integrity:** ASME BPVC Section VIII Div 1 (`UG-27`) minimum thickness, corrosion rate (mpy), remaining safe life, and statutory inspection intervals.
  - **API 570 Process Piping Retirement:** ASME B31.3 Barlow circumferential thickness and Class 1/2/3 inspection interval caps.
  - **API 610 Centrifugal Pump Hydraulics:** Fluid velocity, Reynolds number, Darcy-Weisbach friction loss, and $NPSH_a$ vs $NPSH_r$ cavitation margin checks.
  - **TEMA Shell & Tube Heat Exchanger Rating:** Thermal duty ($Q$), counter-current LMTD, required heat transfer area, and temperature-cross detection.
  - **True Boiling Point (TBP) Crude Assay & Blending:** Linear blending for API gravity, sulfur wt%, kinematic viscosity, TBP distillation cut yields, and Crude Compatibility Index (CCI).
  - **OISD-105 Refinery Turnaround Planner:** 7-phase statutory shutdown execution schedules and battery-limit blinding checklists.
  - **ISA-5.1 P&ID Drawing Discrepancy Inspector:** Automated instrument loop extraction (`FT/FIC/FCV/PT/PIC/PCV/PSV/TT/LIC`) and HAZOP safety gap detection.
- **Cryptographic Merkle DAG Audit Trail:** Every industrial calculation, prompt, inspection, and auth/RBAC action is SHA-256 hash-chained into an append-only JSONL ledger (`data/audit_trail.jsonl`) with tamper verification and compliance export.
- **Departmental Role-Based Access Control (RBAC):** Scopes tool permissions across `OPERATIONS_TAR`, `PROCESS_ENGINEERING`, `RELIABILITY_INSPECTION`, `HSE_SAFETY`, and `EXECUTIVE_MANAGEMENT`.
- **Air-Gap Enforcement:** `ODIN_AIRGAP_ENFORCED=true` and `ALLOW_EXTERNAL_LLM_APIS=false` disable external cloud APIs and live web search by default.
- **Multi-Organization Knowledge Base:** Not limited to MRPL. Each folder in `data/knowledge_base/` is one company; answers are drawn only from the company the question is about (see [Section 9](#9-adding--indexing-datasets)).
- **Grounded Answers:** When the knowledge base has no matching record, ODIN says so instead of inventing facility-specific figures.

---

## 2. System Architecture & Workflow

```
+--------------------------------------------------------------------------------------+
|                ODIN SOVEREIGN AIR-GAPPED BOUNDARY (0-WAN / LOCAL-FIRST)              |
|                                                                                      |
|  +------------------+      HTTP / SSE       +-------------------------------------+  |
|  |   Web UI (SPA)   | <-------------------> |       FastAPI Backend (:7000)       |  |
|  |  static/         |                       |  - app.py + routes/                 |  |
|  +------------------+                       |  - Industrial Calc & P&ID Engine    |  |
|                                             |  - Departmental RBAC & Auth         |  |
|                                             |  - Merkle DAG Audit (SHA-256)       |  |
|                                             +-----+---------------+---------------+  |
|                                                   |               |                  |
|                        +--------------------------+               +---------------+  |
|                        v                                                          v  |
|  +----------------------------------+                  +--------------------------+  |
|  |   Vector RAG & Local Storage     |                  |  Open-Weight LLM Engine  |  |
|  |  - ChromaDB HTTP (:8100 / :8000) |                  |  - Ollama (:11434/v1)    |  |
|  |  - FastEmbed ONNX (all-MiniLM)   |                  |  - vLLM / llama.cpp      |  |
|  |  - SQLite (./data/app.db)        |                  |  (Host or Docker profile)|  |
|  |  - MRPL Corpus (./data/knowledge)|                  +--------------------------+  |
|  +----------------------------------+                                                |
+--------------------------------------------------------------------------------------+
```

### Request & RAG Workflow
1. User sends a query in the Web UI (or REST API).
2. `routes/chat_helpers.py` checks RBAC, air-gap policy, and preprocessing.
3. `src/rag_vector.py` queries ChromaDB (`odin_rag_fastembed` / `odin_rag_custom` collections) using hybrid vector cosine similarity + keyword/tag-ID matching (`VECTOR_WEIGHT=0.7`, `KEYWORD_WEIGHT=0.3`).
4. Relevant MRPL equipment, SOP, HAZOP, or document chunks are injected into the prompt context.
5. FastAPI streams the response from the configured local LLM (`OLLAMA_BASE_URL`) and appends a SHA-256 chained block to the Merkle audit log.

---

## 3. Technology Stack

| Layer | Technology |
| :--- | :--- |
| **Backend API** | Python 3.11+, FastAPI, Uvicorn, Pydantic v2, SQLAlchemy |
| **Frontend UI** | Vanilla ES6 JS, HTML5, CSS3, KaTeX, Mermaid, Highlight.js (vendored in `static/lib/`) |
| **Database** | SQLite (`./data/app.db` default) or PostgreSQL (`psycopg2-binary`) |
| **Vector Store** | ChromaDB (`chromadb-client` 1.5.9 / `chromadb/chroma:1.5.9`) |
| **Embeddings** | Local FastEmbed ONNX (`sentence-transformers/all-MiniLM-L6-v2`) or Ollama HTTP `/v1/embeddings` |
| **Local LLM Serving** | Ollama (default), vLLM, or llama.cpp (OpenAI-compatible `/v1` API) |
| **Document Parsing** | `pypdf`, `PyMuPDF`, `pypdfium2`, `rapidocr_onnxruntime`, `markitdown` (optional `.docx`/`.pptx`/`.xlsx`) |
| **Security & Audit** | `bcrypt`, `cryptography`, `pyotp`, SHA-256 Merkle DAG (`core/audit_merkle.py`) |

---

## 4. Prerequisites & Hardware Requirements

### Software Prerequisites
- **OS:** Windows 10/11, Linux (Ubuntu 20.04+ / RHEL 8+ / Debian), or macOS (Apple Silicon / Intel)
- **Git:** Required to clone the repository
- **Python:** **3.11 or 3.12** recommended (3.11+ required for native runs)
- **Ollama:** [Download Ollama](https://ollama.com/download) for local LLM inference
- **Docker & Docker Compose (Optional but recommended):** Docker Desktop (Windows/macOS) or Docker Engine + Compose v2 (Linux)

### Hardware Recommendations

| Profile | CPU | RAM | GPU / VRAM | Suitable Models |
| :--- | :--- | :--- | :--- | :--- |
| **Minimum (CPU / Small Models)** | 4+ cores | 16 GB | None (CPU) or 6–8 GB VRAM | `qwen2.5:3b`, `qwen3.5:4b`, `llama3.2:3b` |
| **Recommended (Workstation)** | 8+ cores | 16–32 GB | 8–16 GB VRAM (NVIDIA/AMD/Apple Silicon) | `qwen3.5:9b`, `qwen2.5-vl:7b`, `deepseek-r1:8b` |
| **Enterprise / Plant Server** | 16+ cores | 64+ GB | 24–48+ GB VRAM | `deepseek-r1:32b`, `qwen2.5-coder:32b`, `qwen2.5-vl:72b` |

- **Disk Space:** ~5 GB for dependencies + vector index, plus 4–20+ GB per downloaded Ollama model.

---

## 5. Quick Start (Automated Setup)

### Step 1: Clone the Repository
```bash
git clone https://github.com/kartik5858/odin.git
cd odin
```

### Step 2: Run the Automated Setup Script

The setup script configures `.env`, checks Docker and Ollama, prompts before downloading any missing LLM models, initializes SQLite + admin credentials, initializes ChromaDB, and indexes the MRPL dataset.

#### Windows (PowerShell)
```powershell
# Native setup (Python venv + ChromaDB + Ollama check + MRPL RAG index)
powershell -ExecutionPolicy Bypass -File .\setup.ps1

# Setup and immediately launch ODIN
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Start

# Full Docker Compose setup
powershell -ExecutionPolicy Bypass -File .\setup.ps1 -Docker
```

#### Linux / macOS (Bash)
```bash
chmod +x setup.sh

# Native setup (Python venv + ChromaDB + Ollama check + MRPL RAG index)
./setup.sh

# Setup and immediately launch ODIN
./setup.sh --start

# Full Docker Compose setup
./setup.sh --docker
```

> **Note:** Setup scripts never download multi-GB AI models automatically without asking for your confirmation first (unless you explicitly pass `-PullModels` / `--pull-models`).

---

## 6. Manual Step-by-Step Installation

### Option A: Running Without Docker (Native Local Install)

1. **Create and activate a virtual environment:**
   - **Windows (PowerShell):**
     ```powershell
     python -m venv venv
     .\venv\Scripts\Activate.ps1
     ```
   - **Linux / macOS:**
     ```bash
     python3 -m venv venv
     source venv/bin/activate
     ```

2. **Install Python dependencies:**
   ```bash
   pip install --upgrade pip
   pip install -r requirements.txt
   # Required only when running ChromaDB locally without Docker:
   pip install chromadb
   # Optional: enable .docx / .pptx / .xlsx / .xls / .epub extraction in RAG & uploads:
   pip install "markitdown[docx,pptx,xlsx,xls]==0.1.6"
   ```

3. **Create `.env` from template:**
   ```bash
   cp .env.example .env      # Linux/macOS
   copy .env.example .env    # Windows
   ```

4. **Start ChromaDB (port 8100):**
   - **Windows:**
     ```powershell
     .\run-chromadb.ps1
     ```
   - **Linux / macOS (in a separate terminal):**
     ```bash
     mkdir -p data/chroma
     chroma run --host 127.0.0.1 --port 8100 --path ./data/chroma
     ```

5. **Initialize directories, database, admin account, and MRPL RAG index:**
   ```bash
   python setup.py --init-rag
   ```
   > If `ODIN_ADMIN_PASSWORD` is blank in `.env`, `setup.py` prompts you interactively to create an admin password (or generates a temporary one in non-interactive mode).

6. **Start the ODIN backend:**
   ```bash
   python -m uvicorn app:app --host 127.0.0.1 --port 7000
   ```
   Open [http://127.0.0.1:7000](http://127.0.0.1:7000) in your browser.

> **1-Click Native Launchers:** You can also use `.\launch-windows.ps1` (Windows) or `./start-macos.sh` (macOS Apple Silicon; binds port `7860` by default to avoid macOS AirPlay on `7000`).

#### Serving Employees on a Local Network (LAN / VPN, No Docker)
- **Recommended (HTTPS reverse proxy):** Keep ODIN bound to `127.0.0.1:7000` (and ChromaDB on `127.0.0.1:8100`), terminate TLS in Caddy or Nginx on your server's LAN/VPN hostname, and set `ALLOWED_ORIGINS=https://odin.yourcompany.local` and `SECURE_COOKIES=true` in `.env`.
- **Quick LAN testing over HTTP (Windows):**
  ```powershell
  powershell -ExecutionPolicy Bypass -File .\launch-windows.ps1 -BindHost 0.0.0.0 -Port 7000
  ```
  Add `http://<server-lan-ip>:7000` to `ALLOWED_ORIGINS` in `.env` while keeping `CHROMADB_BIND=127.0.0.1`.

#### Remote / Mobile Access Behind Campus or Office Firewalls (Cloudflare Tunnel)
If your server is behind a campus/office NAT or firewall (where LAN peer-to-peer traffic or port forwarding is blocked), you can expose ODIN over HTTPS using **Cloudflare Tunnel** while keeping ODIN bound strictly to `127.0.0.1:7000`:
1. Start ODIN locally (`.\launch-windows.ps1`) and create/verify your **Admin** account at `http://127.0.0.1:7000` first.
2. Install `cloudflared` (`winget install --id Cloudflare.cloudflared` on Windows) and open a second terminal:
   ```powershell
   cloudflared tunnel --protocol http2 --url http://127.0.0.1:7000
   ```
   *(Using `--protocol http2` ensures compatibility on networks that block outbound UDP/QUIC.)*
3. Add the generated `https://...trycloudflare.com` URL to `ALLOWED_ORIGINS` in `.env` (keep `AUTH_ENABLED=true`, `LOCALHOST_BYPASS=false`, and leave `SECURE_COOKIES=` blank to auto-detect HTTPS via `X-Forwarded-Proto`, or set `SECURE_COOKIES=true`), then restart `.\launch-windows.ps1`.
4. For a **permanent custom domain** (instead of a per-session `trycloudflare.com` URL), attach a domain to Cloudflare DNS and use a Named Tunnel (`cloudflared tunnel login`, `cloudflared tunnel create odin`, `cloudflared tunnel route dns odin odin.yourdomain.com`, `cloudflared tunnel run --protocol http2 --url http://127.0.0.1:7000 odin`).

---

### Option B: Running With Docker & Docker Compose (recommended)

Docker Compose runs the ODIN backend (`odin`), persistent ChromaDB (`chromadb`), SearXNG (`searxng`), and ntfy (`ntfy`) on an internal bridge network. The LLM runs in **Ollama on the host machine**.

**Before you start, on the new computer:**
- Install and **start** Docker Desktop (Windows/macOS) or Docker Engine + Compose v2 (Linux). Check with `docker compose version`.
- Install [Ollama](https://ollama.com/download).
- Have internet access for the **first** run only: it downloads the Docker images, Python packages, the ~90 MB embedding model and the LLM. After that ODIN runs fully offline.
- Free disk space: ~8 GB for images + index, plus the LLM (~6 GB for `qwen3.5:9b`).

1. **Clone and create `.env`:**
   ```bash
   git clone https://github.com/kartik5858/odin.git
   cd odin
   cp .env.example .env        # Linux/macOS
   copy .env.example .env      # Windows (PowerShell / CMD)
   ```
   Open `.env` and set the organization this deployment serves (defaults are MRPL):
   ```ini
   ORG_NAME=MRPL
   ORG_FULL_NAME=Mangalore Refinery and Petrochemicals Limited
   ORG_INDUSTRY=Oil & Gas Refining
   ```

2. **Start Ollama on the host and pull the model** (must happen before chatting):
   ```bash
   ollama pull qwen3.5:9b      # or qwen2.5:3b on low-RAM machines (set OLLAMA_MODEL to match)
   ollama list                 # confirm the model is there
   ```
   The container reaches host Ollama at `http://host.docker.internal:11434/v1` automatically.
   - **Linux only:** Ollama listens on `127.0.0.1` by default, which containers cannot reach. Start it with `OLLAMA_HOST=0.0.0.0 ollama serve` (or set it in the Ollama systemd service).
   - **Optional — Ollama inside Docker instead:**
     ```bash
     DOCKER_OLLAMA_BASE_URL=http://ollama:11434/v1 docker compose -f docker-compose.yml -f docker/ollama.yml up -d --build
     docker compose -f docker-compose.yml -f docker/ollama.yml exec ollama ollama pull qwen3.5:9b
     ```

3. **Build and start the stack** (first build takes several minutes):
   - **Standard / CPU:**
     ```bash
     docker compose up -d --build
     ```
   - **NVIDIA GPU (requires NVIDIA Container Toolkit):**
     ```bash
     docker compose -f docker-compose.yml -f docker/gpu.nvidia.yml up -d --build
     ```
   - **AMD ROCm GPU:**
     ```bash
     docker compose -f docker-compose.yml -f docker/gpu.amd.yml up -d --build
     ```
   All four containers should show `Started` / `Healthy`. Check with `docker compose ps`.
   > **macOS:** port 7000 is used by AirPlay Receiver. Set `APP_PORT=7860` in `.env` and open `http://127.0.0.1:7860` instead.

4. **Index the knowledge base** (all organizations; needs internet the first time to fetch the embedding model):
   ```bash
   docker compose exec odin python scripts/index_documents.py --rebuild
   docker compose restart odin
   ```
   Expect `#mrpl: 1 file(s)` and `Indexed 3558 document chunks` for the bundled MRPL corpus (takes ~1–2 minutes on CPU).

5. **Open the UI and create the admin account:**
   Go to [http://127.0.0.1:7000](http://127.0.0.1:7000). On a fresh install with no users, ODIN shows a **first-run setup** screen. Create the admin username and password there. (`ODIN_ADMIN_USER` / `ODIN_ADMIN_PASSWORD` in `.env` are only used by the native `setup.py` path, not by Docker.)

6. **Check RAG is on, then test:**
   In the chat box, open the **+** menu and make sure **RAG** is enabled (a RAG chip appears next to the input). Then try:
   - *"What is the design pressure of column 031-C-139 at MRPL?"* → answered from the corpus
   - *"What is the design pressure of the DHT stripper at MRPL?"* → ODIN says it is not in the knowledge base

7. **Persistence & logs:**
   - ChromaDB persists to `./data/chroma`; SQLite DB, auth, audit log and uploads persist to `./data`.
   - `docker compose down` then `docker compose up -d` keeps all data.
   - View logs: `docker compose logs -f odin`. Each chat logs `RAG for this turn: ON/OFF` and, when a company is named, `RAG search scoped to organization=...`.
   - After **code** changes run `docker compose up -d --build`; after **document** changes run step 4 again.

---

## 7. Environment Variable Configuration

All settings live in `.env` (copied from [`.env.example`](.env.example)).

| Variable | Default | Description |
| :--- | :--- | :--- |
| `ORG_NAME` / `ORG_FULL_NAME` / `ORG_INDUSTRY` | `Default` | Organization this deployment serves (prompts, API title) |
| `ODIN_ACTIVE_ORGANIZATION` | *(empty)* | Lock every search to one organization folder |
| `ODIN_AIRGAP_ENFORCED` | `true` | Blocks live web search fallback in chat (legacy name `MRPL_AIRGAP_ENFORCED` still works) |
| `ALLOW_EXTERNAL_LLM_APIS` | `false` | Restricts inference to local/on-prem endpoints |
| `APP_BIND` / `APP_PORT` | `127.0.0.1` / `7000` | Backend bind address and port |
| `LLM_HOST` | `localhost` | Default host scanned for native local LLM servers |
| `OLLAMA_BASE_URL` | `http://localhost:11434/v1` | Ollama OpenAI-compatible API endpoint (native runs) |
| `OLLAMA_MODEL` | `qwen3.5:9b` | Preferred default Ollama model auto-selected at startup |
| `DOCKER_OLLAMA_BASE_URL` | `http://host.docker.internal:11434/v1` | Ollama URL used inside Docker Compose |
| `CHROMADB_HOST` / `CHROMADB_PORT` | `localhost` / `8100` | Native ChromaDB host & port (Docker overrides to `chromadb:8000`) |
| `CHROMADB_DATA_DIR` | `./data/chroma` | Host directory for persistent ChromaDB storage |
| `EMBEDDING_PROVIDER` | `local_bge` | `local_bge` / `fastembed` uses local ONNX; leave unset to probe HTTP `EMBEDDING_URL` |
| `FASTEMBED_MODEL` | `sentence-transformers/all-MiniLM-L6-v2` | Local FastEmbed ONNX model (~50 MB) |
| `EMBEDDING_URL` / `EMBEDDING_MODEL` | *(optional)* | HTTP embedding endpoint (e.g. `http://localhost:11434/v1/embeddings`) |
| `RAG_SIMILARITY_THRESHOLD` | `0.25` | Minimum hybrid similarity score for RAG context injection |
| `RAG_TOP_K` | `6` | Number of candidate chunks fetched per RAG query |
| `RAG_MAX_RESULTS` | `5` | Maximum matching chunks injected into the prompt |
| `RAG_CHUNK_MAX_CHARS` | `1200` | Maximum characters kept per retrieved chunk |
| `RAG_CONTEXT_MAX_CHARS` | `6000` | Total character budget for retrieved RAG context per turn |
| `DATABASE_URL` | `sqlite:///./data/app.db` | SQLAlchemy database URL (SQLite or PostgreSQL) |
| `AUTH_ENABLED` | `true` | Enables login and departmental RBAC |
| `LOCALHOST_BYPASS` | `false` | Keep `false` on shared/networked employee servers |
| `ALLOWED_ORIGINS` | `http://localhost:7000,...` | Allowed browser origins (add your LAN/HTTPS URL when serving employees) |
| `SECURE_COOKIES` | *(auto)* | Set `true` behind an HTTPS reverse proxy |
| `ODIN_ADMIN_USER` | `admin` | Initial admin username seeded by `setup.py` |
| `ODIN_ADMIN_PASSWORD` | *(empty)* | Optional initial admin password (prompted/generated if empty) |
| `ODIN_AUDIT_LOG_PATH` | `./data/audit_trail.jsonl` | Path to SHA-256 Merkle DAG audit trail file |
| `ODIN_CHAT_UPLOAD_MAX_BYTES` | `52428800` | Max attachment upload size (50 MB for P&ID scans) |

---

## 8. Downloading and Configuring Ollama Models

1. **Verify Ollama is running:**
   ```bash
   ollama list
   ```
   *(If not running, start with `ollama serve`.)*

2. **Pull a model matching your hardware:**
   ```bash
   # Default balanced reasoning & general operations model
   ollama pull qwen3.5:9b

   # Vision & P&ID Drawing Inspection
   ollama pull qwen2.5-vl:7b

   # Industrial Reasoning & HAZOP Analysis
   ollama pull deepseek-r1:8b

   # Technical Code & Automation
   ollama pull qwen2.5-coder:7b
   ```

3. **Set your active default model in `.env`:**
   ```ini
   OLLAMA_MODEL=qwen3.5:9b
   ```
   When ODIN boots, `_auto_seed_local_models()` automatically detects Ollama and registers available models in the UI. You can also switch models anytime in the ODIN Web UI model selector.

---

## 9. Adding & Indexing Datasets

ODIN ships with the synthetic MRPL industrial corpus at [`data/knowledge_base/mrpl_refinery_300page_corpus.json`](data/knowledge_base/mrpl_refinery_300page_corpus.json) (~3,558 structured records across equipment registries, P&ID graphs, SCADA telemetry, SOPs, corrosion logs, HAZOP worksheets, SAP work orders, and SIS matrices).

### Using ODIN for any company (multi-organization knowledge base)

Give each company a unique folder under `data/knowledge_base/`. Use short names made of letters, numbers and underscores. For example, put one company's HR file in `data/knowledge_base/acme_power/hr.csv` and another's in `data/knowledge_base/beta/hr.csv`. Nested folders stay with their parent company. Names such as `Acme Power` and `acme-power` both become `acme_power`, so use distinct tags.

1. Preview the tags with `python scripts/index_documents.py --list-tags`. This reads the folders without connecting to ChromaDB or changing the index.
2. Run `python scripts/index_documents.py --reindex` to refresh the knowledge base in place. For Docker, prefix either command with `docker compose exec odin`. For Windows without an activated environment, replace `python` with `.\venv\Scripts\python.exe`.
3. Enable **RAG** in chat and include the tag in each question. Start a fresh chat when switching companies to avoid carrying over prior answers.

| Question | Documents searched |
| --- | --- |
| `#acme_power What is the leave policy?` | Acme Power only |
| `#beta Where is EMP-042 based?` | Beta only |
| `#acme_power #beta Compare leave policies` | Only the two tagged companies |
| `#unknown What is the leave policy?` | No matches if that tag has no indexed documents |

Use a space before each hashtag. An explicit tag takes priority over company names in the question. With no tag, ODIN looks for known company names, then searches across the index if none match. To limit a deployment to one company, set `ODIN_ACTIVE_ORGANIZATION=acme_power` and restart the app. Conflicting tags return no documents. Tags filter knowledge-base searches only. They do not isolate chat history, memory, web search or user accounts.

Root files belong to `ORG_NAME` except the bundled sample, which always belongs to `#mrpl`. For native runs, `ODIN_KNOWLEDGE_BASE_DIR` can point to another company-folder root. Relative paths resolve from the project directory. For Docker, place company folders under the mounted data directory's `knowledge_base` folder.

**Moving to a new PC** — Transfer the updated source and private company folders separately. Company folders are ignored by Git. Create a fresh environment using [Quick Start](#5-quick-start-automated-setup) and set the profile and model in the new `.env`. Do not copy the old virtual environment or Chroma database. Index from the source documents on the new machine and check the same ID under two different tags.

CSV files with headers and JSON arrays of objects (including named sections) are indexed by row. Other supported documents are split into chunks.

### Index the Default Knowledge Base
Make sure ChromaDB is running first, then run:
```bash
python scripts/index_documents.py
```

### Index a Custom Dataset Directory
Supported formats: `.json`, `.pdf` (with page-number citations), `.txt`, `.md`, `.csv`, `.yaml`, `.yml`, `.py`, `.html`, `.css`, `.js`, plus `.docx`, `.pptx`, `.xlsx`, `.xls`, `.epub` when `markitdown` is installed.

```bash
# Index a custom directory
python scripts/index_documents.py --dir /path/to/your/engineering_docs

# Re-index cleanly (removes previous chunks for that directory before re-adding)
python scripts/index_documents.py --dir ./data/knowledge_base --reindex

# Owner-scoped indexing (for multi-user isolation)
python scripts/index_documents.py --dir /path/to/private_docs --owner admin
```

Inside Docker:
```bash
docker compose exec odin python scripts/index_documents.py --rebuild
docker compose restart odin
```

`--reindex` only replaces chunks from the same directory path. Use `--rebuild` (wipes the document index and indexes from scratch) after switching between native and Docker runs, moving the project folder, or upgrading from an index built before multi-company support.

### Uploading & Managing Company Data via the Web UI
- **Shared Company Knowledge Base (`Settings → Knowledge Base` — Admin only):** Upload company documents directly from the browser, select the target **Company** folder, **Vault** (e.g., `general`, `general_sops`, `pids`, `hazop_studies`, `board_memos`), and **Clearance** (`UNCLASSIFIED` through `SECRET_EXECUTIVE`). Files are saved under `data/knowledge_base/<company>/` with a hidden `.odin_kb_metadata.json` sidecar (so CLI `--reindex` / `--rebuild` preserves vault and clearance tags) and indexed in a background job so large uploads do not time out. Only employees whose department and clearance allow a document's vault/clearance can retrieve it in chat or see it in `/api/company-kb/files`.
- **Personal Documents (`/api/personal/upload`):** Files uploaded via personal RAG routes are scoped to the uploader (`owner`) and remain private to that employee.
- **Employee Onboarding (`Settings → Users` — Admin only):** Create employee accounts with an assigned department, clearance, and optional **Require password change on first login**, or generate single-use / time-limited **Employee Invite Links** (`/login?invite=...`) that pre-assign department and clearance without enabling open signup.

---

## 10. API Endpoints & Usage Examples

Interactive OpenAPI docs are available at `http://127.0.0.1:7000/docs` while the server is running.

> **Authentication note:** `/api/health` and `/api/version` are unauthenticated probes. When `AUTH_ENABLED=true` (default), other endpoints require either a session cookie from `/api/auth/login` (e.g. `curl -c cookies.txt -X POST http://127.0.0.1:7000/api/auth/login -H "Content-Type: application/json" -d '{"username":"admin","password":"..."}'`) or an `Authorization: Bearer <token>` header.

### Health, Readiness & Runtime
- `GET /api/health` — Liveness probe (`{"status": "healthy", ...}`)
- `GET /api/ready` — Readiness check (SQLite DB + writable `data/` dir)
- `GET /api/runtime` — Reports Docker status and resolved `ollama_base_url`

```bash
curl http://127.0.0.1:7000/api/health
curl -b cookies.txt http://127.0.0.1:7000/api/ready
```

### Company Knowledge Base & Employee Onboarding APIs
- `GET /api/company-kb/status` — Knowledge base config, available vaults, clearance levels, and stats
- `GET /api/company-kb/files` — Shared company files visible to the caller's department & clearance
- `POST /api/company-kb/upload` *(Admin)* — Upload company documents with `organization`, `vault`, `clearance`, and background indexing
- `POST /api/company-kb/reindex` *(Admin)* — Background reindex or full rebuild of `data/knowledge_base/`
- `GET /api/company-kb/jobs/{job_id}` *(Admin)* — Poll background indexing job progress
- `DELETE /api/company-kb/file` *(Admin)* — Remove a company document from disk, metadata sidecar, and ChromaDB
- `GET / POST /api/auth/invites`, `DELETE /api/auth/invites/{invite_id}` *(Admin)* — Manage employee onboarding invite links
- `GET /api/auth/invite/{token}`, `POST /api/auth/accept-invite` — Validate and redeem an employee invite link

### Industrial Engineering APIs (`/api/industrial/*`)
- `GET /api/industrial/status`
- `POST /api/industrial/calc/api510`
- `POST /api/industrial/calc/api570`
- `POST /api/industrial/calc/pump`
- `POST /api/industrial/calc/heat_exchanger`
- `POST /api/industrial/calc/crude_blend`
- `POST /api/industrial/calc/turnaround`
- `POST /api/industrial/pid/parse_text`

Example — **API 510 Pressure Vessel Calculation**:
```bash
curl -X POST http://127.0.0.1:7000/api/industrial/calc/api510 \
  -H "Content-Type: application/json" \
  -d '{
    "design_pressure_psi": 250,
    "inside_radius_in": 36,
    "allowable_stress_psi": 17500,
    "joint_efficiency": 1.0,
    "actual_thickness_in": 0.75,
    "corrosion_rate_mpy": 5.0,
    "vessel_tag": "011-V-101"
  }'
```

### Cryptographic Merkle Audit APIs (`/api/audit/*`)
- `GET /api/audit/stats` — Block count, Merkle root, and integrity status
- `GET /api/audit/blocks?limit=50` — Recent chained audit blocks
- `GET /api/audit/verify` — Full chain cryptographic verification
- `GET /api/audit/root` — Current SHA-256 Merkle root
- `POST /api/audit/record` — Append a custom compliance event
- `GET /api/audit/export` — Download `odin_merkle_audit_trail.jsonl`

```bash
curl http://127.0.0.1:7000/api/audit/verify
```

---

## 11. Running Automated Tests

```bash
# Core industrial, audit, P&ID, RBAC, Company KB, invites, and RAG tests
python -m pytest tests/test_company_kb_and_rbac.py tests/test_auth_invites_and_rotation.py tests/test_industrial_calc.py tests/test_industrial_rbac.py tests/test_audit_merkle.py tests/test_audit_routes.py tests/test_pid_inspector.py tests/test_chroma_client.py tests/test_embedding_lanes.py tests/test_rag_index_hidden_dirs.py tests/test_rag_remove_directory_scope.py -q

# Full test suite
python -m pytest -q
```

---

## 12. Troubleshooting Common Errors

| Symptom / Error | Cause & Resolution |
| :--- | :--- |
| **`ChromaDB is not reachable at localhost:8100`** | ChromaDB is not running. Start it with `.\run-chromadb.ps1` (Windows), `chroma run --host 127.0.0.1 --port 8100 --path ./data/chroma` (Linux/macOS), or `docker compose -f docker-compose.chroma.yml up -d`. |
| **`chroma.exe not found in .\venv\Scripts\`** | `requirements.txt` installs `chromadb-client` (for HTTP/Docker). For native non-Docker ChromaDB, run `pip install chromadb`. |
| **ODIN inside Docker cannot reach Ollama** | Do not set `DOCKER_OLLAMA_BASE_URL=http://localhost:11434/v1` inside Docker. Leave the default `http://host.docker.internal:11434/v1` (host Ollama) or run `docker compose -f docker-compose.yml -f docker/ollama.yml up -d` with `DOCKER_OLLAMA_BASE_URL=http://ollama:11434/v1`. On Linux hosts, ensure Ollama listens on `0.0.0.0:11434` (`OLLAMA_HOST=0.0.0.0`) or use the Docker Ollama overlay. |
| **ChromaDB data resets after container recreate** | Ensure your Compose volume mounts to **`/data`** (`./data/chroma:/data`), not the legacy `/chroma/chroma` path used by older Chroma 0.4 images. All ODIN Compose files in this repository are updated to `/data`. |
| **No models shown in UI** | Ensure Ollama is running (`ollama serve`) and at least one model is pulled (`ollama pull qwen3.5:9b`), then restart ODIN or click refresh in **Endpoints / Models**. |
| **First RAG query hangs or fails offline** | FastEmbed downloads `sentence-transformers/all-MiniLM-L6-v2` (~50 MB) into `data/fastembed_cache/` on first use. Run `python setup.py --init-rag` once while online before moving to an air-gapped network. |
| **Answers say "I don't have access to that data" for things that are in the corpus** | RAG is off for the chat (check the **+** menu → RAG) or the index is stale. The log line `RAG for this turn: OFF (ui_toggle=off …)` confirms the toggle. Otherwise run the `--rebuild` command and restart `odin`. |
| **Questions naming a company return nothing** | The index was built before company tags existed. Run `python scripts/index_documents.py --rebuild` (or the Docker equivalent). |
| **`port is already allocated` / port 7000 in use** | Another app uses the port (on macOS: AirPlay Receiver). Set `APP_PORT=7860` in `.env` and restart. |
| **`exec /usr/local/bin/entrypoint.sh: no such file or directory`** | The repo was copied without Git and the script got Windows line endings. Clone with Git (`.gitattributes` keeps `.sh` files LF), or convert `docker/entrypoint.sh` to LF and rebuild. |
| **Slow answers (30–60 s)** | Normal for a 9B model on CPU. Use `qwen2.5:3b`, a GPU profile, and send one warm-up question before demos. |
| **PowerShell blocks `.ps1` execution** | Run with `-ExecutionPolicy Bypass`: `powershell -ExecutionPolicy Bypass -File .\setup.ps1`. |

---

**SIH26117 — Mangalore Refinery and Petrochemicals Limited (MRPL)**  
*Sovereign On-Premise Agentic AI Workbench for Confidential Industrial Operations*
