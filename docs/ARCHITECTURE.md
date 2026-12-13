# System Architecture

## End-to-End Flow

```mermaid
flowchart LR
    subgraph Capture["1. Capture"]
        EXT["Discord-Archiver MV3 Extension"] -->|".html with embedded JSON"| RAW["data/raw/"]
        CONV["DiscordArchiveConverter.exe"] -->|"_full.json / _cleaned.json"| RAW
    end

    subgraph Index["2. Parse and Index"]
        BYU["data/by_user/*.jsonl"]
        PARSE["pipeline/archive.py"]
        DB[("data/catalog.sqlite3 (WAL + FTS5)")]
        RAW --> PARSE --> DB
        BYU --> PARSE
    end

    subgraph Control["3. Interfaces"]
        GUI["FastAPI + Black Square GUI (127.0.0.1:8765)"]
        MCP["Antigravity MCP Server (stdio)"]
        DB <--> GUI
        DB <--> MCP
    end

    subgraph Train["4. Training"]
        PAIR["prepare_dataset.build_dataset_from_catalog"]
        COLAB["colab/exporter.py (.ipynb + .zip + Drive)"]
        LOCAL["pipeline/train.py (Local CUDA QLoRA)"]
        DB --> PAIR
        PAIR --> COLAB --> MODELS["models/<run>/"]
        PAIR --> LOCAL --> MODELS
    end
```

---

## SQLite Catalog Schema (`data/catalog.sqlite3`)

Configured for 1M+ messages on 8 GB RAM machines:
- `PRAGMA journal_mode=WAL` — allows concurrent reads while background imports or exports run.
- `PRAGMA synchronous=NORMAL`, `PRAGMA busy_timeout=15000`, `PRAGMA cache_size=-16384` (16 MiB page cache cap).
- Deduplication on `messages.msg_id` (`INSERT OR IGNORE`), plus file-level `mtime` + `size` tracking in `sources` so re-importing a folder skips unchanged files.

### Tables

| Table | Purpose |
| --- | --- |
| `sources` | Tracks imported file paths, format, mtime, size, and message count for incremental re-imports. |
| `channels` | One row per Discord channel/archive (`id`, `name`, `category`, `notes`, `message_count`, `user_count`, `first_ts`, `last_ts`, `fidelity`, `excluded`). |
| `users` | One row per author (`user_id`, `display_name`, `username`, `message_count`, `allowlisted`, `excluded`, `notes`). |
| `messages` | Canonical message rows (`rid`, `msg_id`, `source_id`, `grp`, `channel_id`, `seq_num`, `author_id`, `timestamp`, `ts_epoch`, `reply_to`, `reply_deleted`, `reply_author`, `reply_excerpt`, `text`, `attachments_json`, `has_attachments`, `key12`, `fidelity`, `excluded`, `starred`). |
| `messages_fts` | External-content SQLite FTS5 virtual table over `(text, display_name, reply_excerpt)` with `unicode61` tokenization. Populated in batch at the end of each import for fast bulk ingestion. |
| `tags`, `message_tags`, `channel_tags` | User-defined monochrome labels for organizing chats and messages. |
| `collections`, `collection_items` | Named training sets combining `include`/`exclude` rules across `channel`, `user`, `tag`, and individual `message` items. |
| `exports` | Full audit log of generated Colab dataset bundles (`name`, `output_dir`, `notebook_path`, `zip_path`, `drive_dir`, `mode`, `model_id`, `gpu_preset`, `train_count`, `val_count`, `config_json`). |

### Chronological Reconstruction from `data/by_user/*.jsonl`

When importing legacy per-user JSONL files whose IDs look like `html-<source_hash>-<12_digit_seq>`, `db.py` extracts `grp = <source_hash>` and `seq_num = int(<seq>)`. Ordering by `(channel_id, grp, seq_num, rid)` restores the exact original channel message sequence across all 3,994 separate user files.

---

## Local GUI Backend (`src/discord_ai_trainer/gui/app.py`)

### Security Boundaries
- Bound strictly to loopback (`127.0.0.1`, `localhost`, or `::1`).
- HTTP middleware rejects non-loopback `Host` headers and cross-origin state-mutating requests (`403`) to prevent DNS-rebinding or drive-by local requests from untrusted browser tabs.
- Frontend (`static/app.js`) constructs DOM nodes exclusively via `document.createElement` and `textContent` (no `innerHTML`), preventing XSS from untrusted Discord message text.

### Visual Design Contract (`static/styles.css`)
- Pure monochrome noir palette: `#000000` canvas, `#0A0A0A` panels, `#121212` inputs, `#1C1C1C` selection, `#1F1F1F`/`#333333` hairline borders, `#F2F2F2`/`#9A9A9A`/`#5C5C5C` text, `#FFFFFF` inverted primary buttons, flat `#E5484D` solely for destructive controls.
- Hard structural rules verified by automated test (`tests/test_gui_api.py`):
  - `border-radius: 0 !important` globally.
  - `box-shadow: none !important` and `text-shadow: none !important` globally.
  - Zero blue, cyan, indigo, or blurple hex values anywhere in CSS.

### REST API Summary

| Method & Endpoint | Function |
| --- | --- |
| `GET /api/health` | Loopback liveness probe |
| `GET /api/stats` | Catalog counts, configured paths, and unindexed file detection |
| `GET /api/presets` | Colab GPU presets and recommended `Qwen2.5` base models |
| `POST /api/import/path` | Start background import job for a file or folder |
| `POST /api/import/upload` | Save uploaded `.html`/`.json`/`.md`/`.jsonl` files into `data/raw/` and index |
| `GET /api/jobs` / `GET /api/jobs/{id}` | Poll live import or Colab export job progress |
| `GET /api/channels`, `PATCH /api/channels/{id}` | List, rename, categorize, or exclude channels |
| `GET /api/users`, `PATCH /api/users/{id}` | Search authors; toggle allowlist or exclude flags |
| `GET /api/messages` | Paginated message query with FTS5 search, date, reply, attachment, starred, exclusion, set & tag filters |
| `GET /api/messages/{rid}`, `GET /api/messages/{rid}/context` | Message details + scrubbed training preview + surrounding thread context |
| `POST /api/messages/bulk` | Bulk star, unstar, exclude, include, tag, untag, or add/remove from set |
| `GET/POST/DELETE /api/tags` | Manage organization tags |
| `GET/POST/DELETE /api/collections` (+ `/items`) | Manage named training sets |
| `POST /api/colab/export`, `GET /api/colab/exports` | Generate and list Colab dataset + `.ipynb` bundles |
| `GET /api/colab/exports/{id}/download/{notebook\|zip}` | Download generated `.ipynb` or `_bundle.zip` |
| `POST /api/colab/exports/{id}/open-folder` | Open Windows Explorer directly to the bundle directory |
