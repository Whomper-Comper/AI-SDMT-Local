# Antigravity MCP Server (`discord-ai-trainer`)

This project includes a local stdio **Model Context Protocol (MCP)** server (`src/discord_ai_trainer/mcp_server/server.py`) that gives Antigravity direct tools to inspect and convert Discord-Archiver files, control the local pure-black GUI app, search/curate your SQLite chat catalog, and build Google Colab training bundles.

---

## Registration in Antigravity

Add this entry to your global Antigravity config at `~/.gemini/config/mcp_config.json` (also saved as a template in `mcp_config.example.json`), replacing `<PATH_TO_REPO>` with your local clone path:

```json
{
  "mcpServers": {
    "discord-ai-trainer": {
      "command": "<PATH_TO_REPO>\\.venv\\Scripts\\python.exe",
      "args": [
        "-m",
        "discord_ai_trainer.mcp_server.server"
      ],
      "env": {
        "DISCORD_AI_ROOT": "<PATH_TO_REPO>",
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

Reload Antigravity (or open **Additional Options (...) → MCP Servers**) to see `discord-ai-trainer` active alongside your other servers.

---

## Available Tools (18)

### Discord Archiver Tools
| Tool | Description |
| --- | --- |
| `archiver_info()` | Returns extension path (`tools/discord-archiver`), version, install instructions, converter status, and files waiting in `data/raw/`. |
| `archiver_inspect_archive(path, sample=3)` | Single-pass inspection of any `.html`, `.json`, `.md`, or `.jsonl` archive: detected format, message/author counts, channels, UTC date span, whether IDs are exact, and sample messages. |
| `archiver_convert_to_jsonl(path, output_path="")` | Converts any supported archive into canonical one-message-per-line JSONL. |
| `archiver_launch_converter()` | Opens the Rust `DiscordArchiveConverter.exe` desktop window. |

### Local GUI Control Tools
| Tool | Description |
| --- | --- |
| `gui_status(port=8765)` | Checks whether the pure-black local chat browser GUI is running. |
| `gui_start(port=8765, open_window=True)` | Launches the GUI server in the background and optionally opens its standalone app window. Safe to call when already running. |
| `gui_stop(port=8765)` | Stops a GUI server instance previously started via `gui_start`. |

### Chat Catalog & Organization Tools
| Tool | Description |
| --- | --- |
| `catalog_stats()` | Counts of channels, users, messages, exclusions, stars, tags, training sets, and Colab exports. |
| `catalog_import(path, force=False)` | Indexes a file or directory (`data/raw`, `data/by_user`, or any custom path) into `data/catalog.sqlite3` with deduplication. |
| `list_chats(query="", limit=50)` | Lists indexed channels ordered by message count with exclusion and tag metadata. |
| `list_users(query="", limit=50)` | Searches indexed Discord authors by display name, username, or user ID. |
| `search_messages(query="", channel_id="", author_id="", date_from="", date_to="", replies_only=False, page=1, limit=20)` | Runs SQLite FTS5 full-text search with optional channel, author, date, and reply filters. |
| `get_message_context(rid, radius=8)` | Fetches surrounding messages before and after a specific message `rid`. |
| `create_training_set(name, channel_ids=None, user_ids=None)` | Creates or appends chats/users to a named training set (`collections`). |
| `list_training_sets()` | Lists all named training sets with their items and matched message counts. |
| `set_exclusion(kind, item_id, excluded=True)` | Excludes or restores a `'chat'` or `'user'` from training datasets. |

### Google Colab Export Tools
| Tool | Description |
| --- | --- |
| `export_for_colab(name, channel_ids=None, collection_id=None, target_user_id="", allow_user_ids=None, mode="hybrid", gpu_preset="colab_t4", model_id="", epochs=1.0, transfer_mode="drive", drive_dir="", date_from="", date_to="", starred_only=False)` | Generates `train.jsonl`, `validation.jsonl`, `manifest.json`, `<name>_bundle.zip`, and `train_<name>.ipynb` (plus optional Drive folder copy). |
| `list_exports()` | Lists past Colab exports with pair counts, model presets, and output paths. |

---

## Example Prompts in Antigravity

- *"Start the Discord chat browser GUI and show me my catalog stats."*
- *"Inspect `data/raw/archive_general_2026-12-12.html`, import it into the catalog, and list the top 10 users."*
- *"Search my Discord messages for 'tournament' from July 2026 and show context around the top match."*
- *"Create a training set called `top-chat` with channel X, exclude bot user Y, and export a Colab T4 bundle synced to `G:\My Drive\discord_ai_trainer`."*

---

## Troubleshooting

- **Server fails to connect:** Verify `.\.venv\Scripts\python.exe -m discord_ai_trainer.mcp_server.server` runs without import errors (Ctrl+C to exit).
- **MCP SDK version:** This server targets `mcp>=1.2,<2` (`FastMCP`), pinned in `pyproject.toml` and `requirements.txt`.
- **Stdout cleanliness:** The MCP protocol uses `stdout` for JSON-RPC frames; never add `print()` calls inside `mcp_server/server.py`.
