# Discord Archiver 2.1 Guide

This studio pairs directly with **[Whomper-Comper/Discord-Archiver](https://github.com/Whomper-Comper/Discord-Archiver)** (v2.1):
- **Packaged Rust/WebAssembly Workspace** (`wasm/archive_engine_bg.wasm`) — streaming imports/exports via IndexedDB and OPFS (no Rust or Node build needed to install).
- **Parallel Export Workers** (`export-pool.js`) — 1–4 browser Web Workers exporting multiple formats concurrently.
- **Resumable Adaptive Collector** (`collector.js`) — `afterId` incremental updates, date bounds, saved rate-limit cooldowns, and pause/resume.
- **Compact JSON / JSONL / `.gz` Exports** — directly readable by this studio's streaming importer without manual conversion.
- **Optional Vencord / Vesktop Companion** (`integrations/vencord/`) — connects Discord Desktop's REST layer to the same local WASM workspace (convenience/no-token-reading; same Discord API rate-limit speed as the browser).

---

## Safety & Terms of Service Warning

> Automating a regular Discord user account violates Discord's Terms of Service ("self-botting" / scraping) and can lead to permanent account suspension.
> - Use sparingly and respect Discord's server rate limits.
> - All processing happens locally in your browser/machine — nothing is sent to third parties.
> - Only archive channels where you have permission to use the messages.

---

## Installing the Extension

Clone the archiver into `tools/discord-archiver` (optional local convenience location, gitignored by this repo):

```powershell
git clone https://github.com/Whomper-Comper/Discord-Archiver.git tools\discord-archiver
```

### Chrome / Edge / Brave
1. Open `chrome://extensions/` (or `edge://extensions/`).
2. Enable **Developer mode**.
3. Click **Load unpacked** and select `tools\discord-archiver` (the folder containing `manifest.json`).
4. Open `discord.com`, click the toolbar **Puzzle Piece** icon, and grant site access.

### Vencord / Vesktop (Optional Desktop Companion)
Custom userplugins require a source-built Vencord installation. From `tools\discord-archiver`, run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/prepare-vencord.ps1
```

Then follow `tools\discord-archiver\integrations\vencord\README.md`.

---

## Exporting & Importing Into This Studio

1. Open a Discord channel, click the **Discord Archiver** icon, and choose **Open archive workspace**.
2. Collect messages (or update an existing cached archive incrementally with **Add more**).
3. Export **Compact JSON** (or **JSONL**, optionally with **gzip `.gz`** enabled).
4. Drop the exported file into `data/raw/` (or drag-and-drop it into the GUI **IMPORT** modal) to index it into `data/catalog.sqlite3`.
