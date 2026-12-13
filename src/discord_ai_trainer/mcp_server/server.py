"""Antigravity MCP server for the Discord archiver, chat catalog, GUI and Colab export.

Run over stdio:  python -m discord_ai_trainer.mcp_server.server
Register it in ~/.gemini/config/mcp_config.json (see docs/MCP_SERVER.md).

stdout is reserved for the MCP protocol: never print() in this module.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from ..colab import exporter
from ..pipeline.archive import archive_files, parse_iso, read_messages, sniff_format
from ..storage import db

ROOT = Path(os.environ.get("DISCORD_AI_ROOT") or Path(__file__).resolve().parents[3]).resolve()
DATA = ROOT / "data"
DB_PATH = Path(os.environ.get("DISCORD_AI_DB") or DATA / "catalog.sqlite3")
ARCHIVER = ROOT / "tools" / "discord-archiver"
PID_FILE = DATA / "gui.pid"
DEFAULT_PORT = 8765

mcp = FastMCP("discord-ai-trainer")


def _conn():
    return db.connect(DB_PATH)


@contextmanager
def session():
    conn = db.connect(DB_PATH)
    try:
        yield conn
    finally:
        conn.close()


def _trim(msg: dict, limit: int = 400) -> dict:
    text = msg.get("text") or ""
    return {"rid": msg["rid"], "msg_id": msg["msg_id"], "channel_id": msg["channel_id"],
            "author_id": msg["author_id"], "author": msg.get("display_name"), "time": msg.get("timestamp"),
            "reply_to": msg.get("reply_to"), "reply_excerpt": msg.get("reply_excerpt"),
            "starred": bool(msg.get("starred")), "excluded": bool(msg.get("excluded")),
            "text": text if len(text) <= limit else text[:limit] + "…"}


# ------------------------------------------------------------------ archiver
@mcp.tool()
def archiver_info() -> dict:
    """Describe the vendored Discord-Archiver browser extension and how to load and use it."""
    manifest = {}
    manifest_path = ARCHIVER / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    raw = DATA / "raw"
    raw_list = [p.name for p in archive_files(raw)][:50] if raw.is_dir() else []
    return {
        "extension_folder": str(ARCHIVER), "version": manifest.get("version"),
        "upstream": "https://github.com/Whomper-Comper/Discord-Archiver",
        "wasm_engine_present": (ARCHIVER / "wasm" / "archive_engine_bg.wasm").is_file(),
        "vencord_companion_folder": str(ARCHIVER / "integrations" / "vencord"),
        "vencord_companion_present": (ARCHIVER / "integrations" / "vencord" / "index.tsx").is_file(),
        "converter_exe": str(ARCHIVER / "DiscordArchiveConverter.exe"),
        "converter_present": (ARCHIVER / "DiscordArchiveConverter.exe").is_file(),
        "raw_drop_folder": str(raw), "raw_files": len(raw_list), "raw_file_names": raw_list,
        "install_steps": [
            "Open chrome://extensions (or edge://extensions) and enable Developer mode.",
            f"Click 'Load unpacked' and choose {ARCHIVER}.",
            "Open a Discord channel, click Discord Archiver -> Open archive workspace, and export Compact JSON / JSONL (.gz supported).",
            f"Move the exported file into {raw} and run catalog_import (or use the GUI IMPORT modal).",
        ],
        "warning": "Automating a user account violates Discord's Terms of Service and can get the account banned. "
                   "Archive only chats you are allowed to, sparingly.",
    }


@mcp.tool()
def archiver_inspect_archive(path: str, sample: int = 3) -> dict:
    """Inspect an archive file (HTML, converter JSON, Markdown or JSONL): format, message count, authors, date range."""
    file = Path(path).expanduser()
    if not file.is_file():
        return {"error": f"File not found: {file}"}
    authors: dict[str, str] = {}
    count, first, last, samples, channels, first_id = 0, None, None, [], set(), None
    for msg in read_messages(file):
        count += 1
        if first_id is None:
            first_id = str(msg.get("id") or "")
        authors[msg["author_id"]] = msg.get("display_name") or msg["author_id"]
        channels.add(msg["channel_id"])
        ts = parse_iso(msg.get("timestamp"))
        if ts is not None:
            first = ts if first is None else min(first, ts)
            last = ts if last is None else max(last, ts)
        if len(samples) < sample:
            samples.append({"author": msg.get("display_name"), "time": msg.get("timestamp"), "text": (msg.get("text") or "")[:200]})
    fmt = lambda t: time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t)) if t else None
    return {"format": sniff_format(file), "messages": count, "authors": len(authors), "channels": sorted(channels)[:20],
            "first_message_utc": fmt(first), "last_message_utc": fmt(last), "sample": samples,
            "exact_ids": bool(first_id and not first_id.startswith("html-"))}


@mcp.tool()
def archiver_convert_to_jsonl(path: str, output_path: str = "") -> dict:
    """Convert any supported archive into canonical JSONL (one message per line). Replaces the converter GUI for scripts."""
    source = Path(path).expanduser()
    if not source.is_file():
        return {"error": f"File not found: {source}"}
    target = Path(output_path).expanduser() if output_path else DATA / "raw" / (source.stem + ".jsonl")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.resolve() == source.resolve():
        return {"error": "Output must differ from the input file"}
    count = 0
    with target.open("w", encoding="utf-8") as out:
        for msg in read_messages(source):
            out.write(json.dumps(msg, ensure_ascii=False) + "\n")
            count += 1
    return {"output": str(target), "messages": count}


@mcp.tool()
def archiver_launch_converter() -> dict:
    """Open the Rust desktop DiscordArchiveConverter app (HTML to full/cleaned/messages JSON)."""
    exe = ARCHIVER / "DiscordArchiveConverter.exe"
    if not exe.is_file():
        return {"error": f"Converter not found: {exe}"}
    subprocess.Popen([str(exe)], cwd=str(ARCHIVER))
    return {"launched": str(exe)}


# ------------------------------------------------------------------ GUI
def _gui_url(port: int) -> str:
    return f"http://127.0.0.1:{port}"


def _gui_up(port: int) -> bool:
    try:
        with urllib.request.urlopen(_gui_url(port) + "/api/health", timeout=1.5) as resp:
            return b"discord-ai-trainer" in resp.read()
    except Exception:
        return False


@mcp.tool()
def gui_status(port: int = DEFAULT_PORT) -> dict:
    """Report whether the local black chat-browser GUI is running."""
    return {"running": _gui_up(port), "url": _gui_url(port)}


@mcp.tool()
def gui_start(port: int = DEFAULT_PORT, open_window: bool = True) -> dict:
    """Start the local GUI server in the background (and open its window). Safe to call if already running."""
    url = _gui_url(port)
    if not _gui_up(port):
        DATA.mkdir(parents=True, exist_ok=True)
        flags = 0
        if os.name == "nt":
            flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        env = dict(os.environ, DISCORD_AI_ROOT=str(ROOT))
        proc = subprocess.Popen([sys.executable, "-m", "discord_ai_trainer.gui", "--no-open", "--port", str(port)],
                                cwd=str(ROOT), env=env, creationflags=flags, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        PID_FILE.write_text(str(proc.pid))
        for _ in range(40):
            if _gui_up(port):
                break
            time.sleep(0.25)
        else:
            return {"running": False, "error": "GUI did not start within 10 seconds", "url": url}
    if open_window:
        from ..gui.__main__ import open_window as launch
        launch(url, True)
    return {"running": True, "url": url}


@mcp.tool()
def gui_stop(port: int = DEFAULT_PORT) -> dict:
    """Stop a GUI server that was started with gui_start."""
    if not PID_FILE.is_file():
        return {"stopped": False, "reason": "No GUI started by this MCP server (no pid file)."}
    pid = int(PID_FILE.read_text().strip() or 0)
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        else:
            os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        return {"stopped": False, "reason": str(exc)}
    PID_FILE.unlink(missing_ok=True)
    return {"stopped": True, "pid": pid}


# ------------------------------------------------------------------ catalog
@mcp.tool()
def catalog_stats() -> dict:
    """Counts of chats, users, messages, tags, sets and Colab exports in the catalog."""
    with session() as conn:
        return db.stats(conn)


@mcp.tool()
def catalog_import(path: str, force: bool = False) -> dict:
    """Index an archive file or folder (HTML/JSON/Markdown/JSONL) into the catalog. May take a minute for big folders."""
    target = Path(path).expanduser()
    if not target.exists():
        return {"error": f"Path not found: {target}"}
    conn = _conn()
    try:
        return db.import_path(conn, target, force=force)
    finally:
        conn.close()


@mcp.tool()
def list_chats(query: str = "", limit: int = 50) -> list[dict]:
    """List indexed chats (channels) by size, optionally filtered by name or id."""
    with session() as conn:
        return [{k: c[k] for k in ("id", "name", "category", "message_count", "user_count", "excluded", "tags")}
                for c in db.list_channels(conn, query, limit)]


@mcp.tool()
def list_users(query: str = "", limit: int = 50) -> list[dict]:
    """Search authors by display name, username or ID, most active first."""
    with session() as conn:
        return db.list_users(conn, query, 1, min(limit, 200))["items"]


@mcp.tool()
def search_messages(query: str = "", channel_id: str = "", author_id: str = "", date_from: str = "",
                    date_to: str = "", replies_only: bool = False, page: int = 1, limit: int = 20) -> dict:
    """Full-text search messages (SQLite FTS5). Dates are YYYY-MM-DD. Returns trimmed messages."""
    filters = {"q": query, "channel_ids": [channel_id] if channel_id else [], "author_ids": [author_id] if author_id else [],
               "date_from": date_from, "date_to": date_to, "replies_only": replies_only}
    with session() as conn:
        result = db.search_messages(conn, filters, page, min(limit, 100))
    return {"total": result["total"], "page": result["page"], "pages": result["pages"],
            "items": [_trim(m) for m in result["items"]]}


@mcp.tool()
def get_message_context(rid: int, radius: int = 8) -> dict:
    """Return the messages around one message (by `rid` from search results) to read the surrounding conversation."""
    with session() as conn:
        ctx = db.message_context(conn, rid, min(radius, 50))
    if not ctx:
        return {"error": "Message not found"}
    return {"anchor": rid, "items": [_trim(m) for m in ctx["items"]]}


@mcp.tool()
def create_training_set(name: str, channel_ids: list[str] | None = None, user_ids: list[str] | None = None) -> dict:
    """Create (or extend) a named training set made of chats and/or users. Use it later in export_for_colab."""
    with session() as conn:
        cid = db.create_collection(conn, name)
        for ch in channel_ids or []:
            db.collection_item(conn, cid, "channel", ch)
        for user in user_ids or []:
            db.collection_item(conn, cid, "user", user)
        return {"collection_id": cid, "items": len(channel_ids or []) + len(user_ids or [])}


@mcp.tool()
def list_training_sets() -> list[dict]:
    """List training sets with their items and message counts."""
    with session() as conn:
        return db.list_collections(conn)


@mcp.tool()
def set_exclusion(kind: str, item_id: str, excluded: bool = True) -> dict:
    """Exclude/restore a chat ('chat') or user ('user') from training."""
    with session() as conn:
        if kind == "chat":
            db.update_channel(conn, item_id, excluded=excluded)
        elif kind == "user":
            db.update_user(conn, item_id, excluded=excluded)
        else:
            return {"error": "kind must be 'chat' or 'user'"}
    return {"ok": True, "kind": kind, "item_id": item_id, "excluded": excluded}


@mcp.tool()
def export_for_colab(name: str, channel_ids: list[str] | None = None, collection_id: int | None = None,
                     target_user_id: str = "", allow_user_ids: list[str] | None = None, mode: str = "hybrid",
                     gpu_preset: str = "colab_t4", model_id: str = "", epochs: float = 1.0,
                     transfer_mode: str = "drive", drive_dir: str = "", date_from: str = "", date_to: str = "",
                     starred_only: bool = False) -> dict:
    """Build a Colab training bundle (train/validation JSONL, .ipynb notebook, zip) from any chat/set/user selection.

    gpu_preset: colab_t4 | colab_l4 | colab_a100.  mode: hybrid | reply | adjacent.
    transfer_mode: drive (needs Google Drive; set drive_dir to the local Drive-sync folder to auto-copy) | upload.
    """
    config = {"name": name, "channel_ids": channel_ids or [], "collection_id": collection_id,
              "target_user_id": target_user_id or None, "allow_user_ids": allow_user_ids or [], "mode": mode,
              "gpu_preset": gpu_preset, "model_id": model_id or None, "epochs": epochs,
              "transfer_mode": transfer_mode, "drive_dir": drive_dir or None, "date_from": date_from or None,
              "date_to": date_to or None, "starred_only": starred_only}
    config = {k: v for k, v in config.items() if v not in (None, "", [])}
    conn = _conn()
    try:
        return exporter.export_for_colab(conn, config, DATA / "colab_exports")
    except ValueError as exc:
        return {"error": str(exc)}
    finally:
        conn.close()


@mcp.tool()
def list_exports() -> list[dict]:
    """List past Colab export bundles with their file locations."""
    with session() as conn:
        return [{k: e[k] for k in ("id", "name", "created_at", "output_dir", "notebook_path", "zip_path",
                                   "drive_dir", "mode", "model_id", "gpu_preset", "train_count", "val_count")}
                for e in db.list_exports(conn)]


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
