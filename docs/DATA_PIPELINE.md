# Data Pipeline & Local Training

All data processing scripts live in `src/discord_ai_trainer/pipeline/` and stream messages without loading entire multi-GB exports into RAM.

---

## 1. Supported Input Formats (`archive.py`)

`archive.read_messages(path)` automatically detects and yields canonical message dictionaries from seven formats (all transparently supporting `.gz` gzip streaming):

| Format | Fidelity Tag | How It Works |
| --- | --- | --- |
| **Discord-Archiver 2.1 Compact JSON** | `compact_json` | Streams `"messages": [...]` in 2 MiB chunks and decodes compact tuples (`i`, `h`, `a`, `t`, `c`, `r`, `m`) with document-level channel inheritance. Best compact input for AI training. |
| **Discord-Archiver 2.1 Normalized JSONL/NDJSON** | `normalized_jsonl` | Streams one normalized message object per line (`.jsonl`, `.ndjson`, `.jsonl.gz`). |
| **Discord-Archiver HTML (embedded JSON)** | `embedded_json` | Streams in 4 MiB chunks to locate `<script type="application/json" id="discord-archive-data">`. Preserves exact Discord snowflake IDs, `channel_id`, `author.id`, ISO UTC timestamps, and reply links. |
| **Legacy Discord-Archiver HTML** | `legacy_html` | Streaming `lxml.etree.iterparse` over `.chatlog__message-container`, including grouped authors, midnight rollovers, and `.reply-context`. |
| **Normalized Full/Cleaned JSON** | `converter_json` | Streams `_full.json` and `_cleaned.json` (`schema_version: 1`) in 2 MiB chunks with bounded memory even on 1 GB+ files. |
| **Neurone Markdown** | `markdown` | Streaming parser for `## Message <id>` fenced `txt` blocks with exact reply references and deleted-parent detection. |
| **Per-User JSONL** | `by_user_jsonl` | Reads `<user_id>.jsonl` outputs produced by `isolate_users.py` (automatically skips `train.jsonl` / `validation.jsonl` pair files). |

---

## 2. Per-User Extraction (`isolate_users.py`)

Split any raw archive file or directory into per-author JSONL files plus a summary `users.csv` (bounded to 64 open file handles):

```powershell
.\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.isolate_users `
  --input data\raw `
  --output data\by_user_new
```

Filter to specific user IDs:

```powershell
.\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.isolate_users `
  --input data\raw `
  --output data\one_user `
  --user-id 123456789012345678
```

---

## 3. Reply Pair Generation & PII Scrubbing (`prepare_dataset.py`)

### Pairing Modes
- **`hybrid` (default):** Uses direct replies whenever present (matching exact `reply_to` IDs, or matching legacy HTML `reply_excerpt` + `reply_author` when excerpt length is >= 12 chars). For non-reply messages, uses up to 3 recent messages from the same channel within 5 minutes on the same UTC calendar day (skipping same-author follow-ups). Deleted or missing reply parents are **never** silently paired with an unrelated neighbor.
- **`reply`:** Direct reply pairs only (highest conversational relevance, fewer total rows).
- **`adjacent`:** Chronological nearby pairs only, ignoring reply links.

### Scrubbing & Anonymization
Before writing training pairs, `scrub()` replaces:
- Discord token-like strings → `[SECRET]`
- Email addresses → `[EMAIL]`
- HTTP/HTTPS URLs → `[LINK]`
- User mentions → `@member`
- `@everyone` / `@here` → `@group`

Authors inside each prompt are replaced with ephemeral per-example aliases (`[Member 1]`, `[Member 2]`, …). Real display names, user IDs, and channel IDs are omitted from `train.jsonl`.

### Channel-Day Validation Split
Rows are assigned to `train.jsonl` or `validation.jsonl` by hashing `<channel_id>:<YYYY-MM-DD>` rather than individual messages, preventing adjacent replies from leaking across train/validation splits.

### CLI Usage

```powershell
.\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.prepare_dataset `
  --input data\raw `
  --output data\datasets\my_run `
  --mode hybrid `
  --validation-percent 5
```

Useful options:
- `--target-user-id <id>` — only train assistant completions authored by one consenting user.
- `--allow-users-file allowed.txt` — restrict both prompts and completions to listed user IDs.
- `--sample-rate 0.1` — deterministic 10% hash subsample.
- `--validation-percent 0` — disable validation holdout for small archives.

### Catalog API Mode (Used by GUI & MCP Server)
`build_dataset_from_catalog(conn, output_dir, config)` runs the exact same scrubbing, reply-lookup, and splitting logic directly over `data/catalog.sqlite3`, honoring channel/set/tag/date selections, `starred_only`, and excluded chats/users/messages.

---

## 4. Local GPU Training & Chat (`train.py`, `chat.py`)

For local training on an NVIDIA GPU (tuned for **RTX 3050 6 GB VRAM + 8 GB RAM**):

1. Install a CUDA-enabled PyTorch build matching your NVIDIA driver from [pytorch.org](https://pytorch.org/get-started/locally/).
2. Install GPU dependencies:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-gpu.txt
```

3. Run a quick 300-step sanity test:

```powershell
.\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.train `
  --data data\datasets\all `
  --output models\local-test `
  --steps 300
```

4. Chat with your adapter (works identically for adapters trained locally OR downloaded from Google Colab):

```powershell
.\.venv\Scripts\python.exe -m discord_ai_trainer.pipeline.chat --adapter models\local-test
```

Inside chat, type `/reset` to clear history or `/exit` to quit.
