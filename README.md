# AI-SDMT-Local (AI — Scraped Data Management Tool — Local)

An organized local workspace for managing scraped Discord chats, browsing and curating messages in a **pure-black square GUI**, generating reply datasets, training QLoRA adapters either **locally (RTX 3050 6 GB)** or on **Google Colab (T4 / L4 / A100)**, and controlling everything from Antigravity via an **MCP server**.

---

## Quick Start

### 1. Launch the Local Chat Browser GUI
Double-click `launch_gui.bat`, or run from PowerShell:

```powershell
.\launch_gui.ps1
```

This creates/uses `.venv`, starts the local FastAPI server at `http://127.0.0.1:8765`, and opens a clean standalone Edge/Chrome app window (pure `#000000` black, sharp `0px` corners, zero blue glow).

Options:
- `.\launch_gui.ps1 -Port 8770` — use a custom loopback port.
- `.\launch_gui.ps1 -Browser` — open in your default browser tab instead of an app window.
- `.\launch_gui.ps1 -NoOpen` — start the API server only.

### 2. Import & Browse Your Extracted Chats
1. Export any Discord channel using [Discord Archiver 2.1](https://github.com/Whomper-Comper/Discord-Archiver) (Rust/WASM browser extension or its optional Vencord desktop companion; **Compact JSON** or **JSONL / `.gz`** recommended — see [docs/ARCHIVER_GUIDE.md](docs/ARCHIVER_GUIDE.md)).
2. Drop `.html`, `.json`, `.jsonl`, `.ndjson`, `.md`, or `.gz` archives into `data/raw/` (or drag-and-drop them into the GUI **IMPORT** modal).
3. Browse, full-text search (`/`), star, tag, exclude noisy messages/users, and group chats into named **SETS** (collections).

### 3. Train on Google Colab (Any Chat, User, or Set)
1. In the GUI, narrow your scope in the left rail (select one or more **CHATS**, a **SET**, a **TAG**, or a specific **USER**).
2. Click **TRAIN IN COLAB** in the top bar.
3. Choose pairing mode (`hybrid`, `reply`, or `adjacent`), GPU preset (`Colab Free T4`, `Pro L4`, `Pro A100`), base `Qwen2.5` model, and transfer mode (**Google Drive** sync folder or **Upload Zip**).
4. Click **BUILD NOTEBOOK + DATASET** → open `train_<run>.ipynb` in Google Colab → **Runtime → Run all**.
5. Download `adapter_<run>.zip`, unzip it into `models/<run>/`, and chat locally:

```powershell
.\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.chat --adapter models\<run>
```

---

## Directory Map

```text
discord_ai_trainer/
├── README.md                          # This guide
├── pyproject.toml                     # Editable package definition & CLI entrypoints
├── requirements.txt                   # CPU / GUI / parser / MCP dependencies
├── requirements-gpu.txt               # Local NVIDIA CUDA QLoRA training dependencies
├── launch_gui.bat / launch_gui.ps1    # One-click Windows GUI launchers
├── mcp_config.example.json            # Antigravity MCP config snippet
├── docs/
│   ├── ARCHITECTURE.md                # System architecture, SQLite WAL+FTS5 schema & API
│   ├── DATA_PIPELINE.md               # 5-format streaming parser, scrubbing, pairing & local training
│   ├── ARCHIVER_GUIDE.md              # Vendored Whomper-Comper/Discord-Archiver + Rust converter
│   ├── COLAB_TRAINING.md              # End-to-end Google Colab QLoRA training & adapter import
│   └── MCP_SERVER.md                  # Antigravity MCP server registration & 18-tool reference
├── src/discord_ai_trainer/
│   ├── pipeline/
│   │   ├── archive.py                 # Streaming parser (v2.1 compact JSON, normalized JSONL, .gz, HTML, MD, by-user JSONL)
│   │   ├── isolate_users.py           # Extract per-user <user_id>.jsonl + users.csv
│   │   ├── prepare_dataset.py         # Reply/hybrid/adjacent dataset builder (CLI + SQLite catalog mode)
│   │   ├── train.py                   # Local RTX 3050 6 GB / 8 GB RAM streaming QLoRA trainer
│   │   └── chat.py                    # Local 4-bit LoRA interactive CLI chat
│   ├── storage/
│   │   └── db.py                      # SQLite WAL + FTS5 catalog with multi-worker multi-file import
│   ├── colab/
│   │   └── exporter.py                # Dataset bundle, zip packager & nbformat v4.5 Colab .ipynb generator
│   ├── gui/
│   │   ├── __main__.py                # Server launcher & standalone app-window opener
│   │   ├── app.py                     # FastAPI loopback-only REST API & background job tracker
│   │   └── static/                    # Pure-black square zero-blue-glow frontend (index.html, styles.css, app.js)
│   └── mcp_server/
│       └── server.py                  # Antigravity stdio MCP server (18 tools for archiver, GUI, catalog & Colab)
├── tools/
│   └── discord-archiver/              # Optional local clone of Whomper-Comper/Discord-Archiver v2.1 (gitignored)
├── data/                              # Local chat archives, SQLite catalog & Colab exports (gitignored)
│   ├── raw/                           # Drop scraped .html / .json / .jsonl / .gz / .md archives here
│   ├── by_user/                       # Optional per-user JSONL files + users.csv
│   ├── datasets/                      # Generated local train.jsonl & validation.jsonl datasets
│   ├── colab_exports/                 # Generated Colab bundles & .ipynb notebooks
│   └── catalog.sqlite3                # Local SQLite WAL + FTS5 catalog database
├── models/                            # Saved local or Colab-downloaded LoRA adapters (gitignored)
└── tests/                             # Full Python unit, API, CSS-contract, Colab & MCP test suites
```

---

## CLI Entrypoints

After installing (`pip install -e .`), you can run tools either as `python -m discord_ai_trainer...` or via scripts in `.venv\Scripts\`:

| Command | Purpose |
| --- | --- |
| `discord-ai-gui` | Start the local pure-black chat browser GUI (`127.0.0.1:8765`) |
| `discord-ai-mcp` | Run the Antigravity stdio MCP server |
| `discord-ai-isolate` | Split raw HTML/JSON/MD archives into `by_user/<id>.jsonl` + `users.csv` |
| `discord-ai-prepare` | Build `train.jsonl` & `validation.jsonl` directly from archive files |
| `discord-ai-train` | Run local 4-bit NF4 QLoRA training (requires CUDA PyTorch + `requirements-gpu.txt`) |
| `discord-ai-chat` | Chat locally in the terminal with a trained LoRA adapter |

---

## Documentation Index

- **[Architecture & Schema](docs/ARCHITECTURE.md)** — data flow, SQLite WAL/FTS5 tables, loopback security, REST endpoints.
- **[Data Pipeline & Local Training](docs/DATA_PIPELINE.md)** — all 5 archive formats, PII scrubbing, reply pairing, RTX 3050 training.
- **[Discord Archiver Guide](docs/ARCHIVER_GUIDE.md)** — installing `tools/discord-archiver`, embedded exact JSON, Rust `DiscordArchiveConverter.exe`.
- **[Google Colab Training Guide](docs/COLAB_TRAINING.md)** — GPU presets, Drive sync vs direct upload, resuming checkpoints, importing adapters.
- **[Antigravity MCP Server Guide](docs/MCP_SERVER.md)** — global MCP config registration and all 18 exposed tools.

---

## Running Tests

```powershell
# Python pipeline, SQLite catalog, Colab exporter, GUI API, CSS contract, and MCP tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## Privacy & Safety Reminder

- Only archive and train on conversations where you have permission to use the messages.
- Automating a Discord user account violates Discord's Terms of Service and can result in account suspension — archive sparingly.
- `prepare_dataset.py` scrubs common URLs, emails, Discord mentions, and token patterns, but this is not an exhaustive privacy guarantee; inspect your curated data before training or uploading to cloud storage.
