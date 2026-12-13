"""SQLite (WAL + FTS5) catalog of every imported Discord message.

One database file (default ``data/catalog.sqlite3``) holds channels, users,
messages, tags, training collections and past Colab exports.  All functions take
an open ``sqlite3.Connection`` obtained from :func:`connect`.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable

from ..pipeline.archive import archive_files, parse_iso, read_messages, sniff_format
from ..pipeline.prepare_dataset import reply_key, scrub

SCHEMA = """
CREATE TABLE IF NOT EXISTS sources(
  id INTEGER PRIMARY KEY, path TEXT UNIQUE, filename TEXT, format TEXT,
  imported_at TEXT, message_count INTEGER DEFAULT 0, mtime REAL, size INTEGER);
CREATE TABLE IF NOT EXISTS channels(
  id TEXT PRIMARY KEY, name TEXT, category TEXT DEFAULT '', notes TEXT DEFAULT '',
  message_count INTEGER DEFAULT 0, user_count INTEGER DEFAULT 0,
  first_ts REAL, last_ts REAL, fidelity TEXT, excluded INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS users(
  user_id TEXT PRIMARY KEY, display_name TEXT, username TEXT,
  message_count INTEGER DEFAULT 0, allowlisted INTEGER DEFAULT 0,
  excluded INTEGER DEFAULT 0, notes TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS messages(
  rid INTEGER PRIMARY KEY, msg_id TEXT UNIQUE NOT NULL, source_id INTEGER, grp TEXT,
  channel_id TEXT NOT NULL, seq_num INTEGER DEFAULT 0, author_id TEXT NOT NULL,
  display_name TEXT, username TEXT, timestamp TEXT, ts_epoch REAL, edited_at TEXT,
  reply_to TEXT, reply_deleted INTEGER DEFAULT 0, reply_author TEXT, reply_excerpt TEXT,
  text TEXT NOT NULL DEFAULT '', attachments_json TEXT, has_attachments INTEGER DEFAULT 0,
  key12 TEXT, fidelity TEXT, excluded INTEGER DEFAULT 0, starred INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_msg_chan_ts ON messages(channel_id, ts_epoch, seq_num);
CREATE INDEX IF NOT EXISTS idx_msg_chan_grp ON messages(channel_id, grp, seq_num);
CREATE INDEX IF NOT EXISTS idx_msg_author ON messages(author_id);
CREATE INDEX IF NOT EXISTS idx_msg_key ON messages(channel_id, key12, ts_epoch);
CREATE INDEX IF NOT EXISTS idx_msg_reply ON messages(reply_to);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text, display_name, reply_excerpt, content='messages', content_rowid='rid', tokenize='unicode61');
CREATE TABLE IF NOT EXISTS tags(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, description TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS message_tags(rid INTEGER NOT NULL, tag_id INTEGER NOT NULL, PRIMARY KEY(rid, tag_id));
CREATE TABLE IF NOT EXISTS channel_tags(channel_id TEXT NOT NULL, tag_id INTEGER NOT NULL, PRIMARY KEY(channel_id, tag_id));
CREATE TABLE IF NOT EXISTS collections(
  id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, description TEXT DEFAULT '', created_at TEXT);
CREATE TABLE IF NOT EXISTS collection_items(
  collection_id INTEGER NOT NULL, item_type TEXT NOT NULL, item_id TEXT NOT NULL,
  mode TEXT NOT NULL DEFAULT 'include', PRIMARY KEY(collection_id, item_type, item_id));
CREATE TABLE IF NOT EXISTS exports(
  id INTEGER PRIMARY KEY, name TEXT, created_at TEXT, output_dir TEXT, notebook_path TEXT,
  zip_path TEXT, drive_dir TEXT, mode TEXT, model_id TEXT, gpu_preset TEXT,
  train_count INTEGER, val_count INTEGER, config_json TEXT);
"""

FROM_MSG = ("FROM messages m LEFT JOIN users u ON u.user_id = m.author_id "
            "LEFT JOIN channels c ON c.id = m.channel_id")
EXCLUDED_EXPR = "(m.excluded=1 OR COALESCE(u.excluded,0)=1 OR COALESCE(c.excluded,0)=1)"
HTML_ID = re.compile(r"^html-([0-9a-f]+)-(\d+)$")


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA cache_size=-16384")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# FTS query sanitiser
# --------------------------------------------------------------------------
def fts_query(text: str | None) -> str | None:
    """Turn free text into a safe FTS5 query (AND of prefix terms / phrases)."""
    if not text:
        return None
    parts: list[str] = []
    for token in re.findall(r'"[^"]*"|\S+', text):
        words = re.findall(r"\w+", token)
        if not words:
            continue
        if token.startswith('"') or len(words) > 1:
            parts.append('"' + " ".join(words) + '"')
        else:
            parts.append('"' + words[0] + '"*')
    return " ".join(parts) or None


# --------------------------------------------------------------------------
# import
# --------------------------------------------------------------------------
def _row_tuple(msg: dict, source_id: int, index: int, fmt: str) -> tuple | None:
    text = msg.get("text") or ""
    mid = msg.get("id")
    if not mid or not msg.get("author_id"):
        return None
    match = HTML_ID.match(str(mid))
    grp, seq = (match.group(1), int(match.group(2))) if match else (f"src{source_id}", index)
    atts = msg.get("attachments") or []
    return (str(mid), source_id, grp, str(msg["channel_id"]), seq, str(msg["author_id"]),
            msg.get("display_name"), msg.get("username"), msg.get("timestamp"),
            parse_iso(msg.get("timestamp")), msg.get("edited_at"), msg.get("reply_to"),
            1 if msg.get("reply_deleted") else 0, msg.get("reply_author"),
            msg.get("reply_excerpt"), text,
            json.dumps(atts, ensure_ascii=False) if atts else None,
            1 if atts else 0, reply_key(scrub(text)), msg.get("fidelity") or fmt)


def _parse_file_for_db(file: Path, source_id: int, fmt: str) -> tuple[list[tuple], dict[str, str]]:
    rows: list[tuple] = []
    cnames: dict[str, str] = {}
    for index, msg in enumerate(read_messages(file)):
        rec = _row_tuple(msg, source_id, index, fmt)
        if rec is None:
            continue
        if msg.get("channel_name"):
            cnames[str(msg["channel_id"])] = msg["channel_name"]
        rows.append(rec)
    return rows, cnames


def import_path(conn: sqlite3.Connection, path: str | Path,
                progress: Callable[[dict], None] | None = None,
                force: bool = False, batch: int = 2500, workers: int | None = None) -> dict:
    """Index a file or folder of archives. Safe to re-run (deduplicated by message ID).

    For folders with multiple moderate-sized files (<50 MiB each), parses files in
    parallel via a bounded worker pool while writing on the single SQLite WAL connection.
    Large single files stream directly row-by-row to stay low-RAM.
    """
    path = Path(path)
    files = list(archive_files(path))
    stats = {"files_total": len(files), "files_done": 0, "files_skipped": 0,
             "messages_read": 0, "messages_inserted": 0, "errors": []}
    start_rid = conn.execute("SELECT COALESCE(MAX(rid),0) FROM messages").fetchone()[0]
    channel_names: dict[str, str] = {}
    sql = ("INSERT OR IGNORE INTO messages(msg_id, source_id, grp, channel_id, seq_num, author_id, "
           "display_name, username, timestamp, ts_epoch, edited_at, reply_to, reply_deleted, "
           "reply_author, reply_excerpt, text, attachments_json, has_attachments, key12, fidelity) "
           "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")
    last_report = 0.0

    def report(force_emit: bool = False) -> None:
        nonlocal last_report
        if progress and (force_emit or time.monotonic() - last_report > 0.4 or stats["files_done"] == stats["files_total"]):
            last_report = time.monotonic()
            progress(dict(stats))

    pending_small: list[tuple[Path, object, int, str]] = []
    pending_large: list[tuple[Path, object, int, str]] = []
    size_cap = 50 * 1024 * 1024

    for file in files:
        st = file.stat()
        row = conn.execute("SELECT id, mtime, size FROM sources WHERE path=?", (str(file.resolve()),)).fetchone()
        if row and not force and row["mtime"] == st.st_mtime and row["size"] == st.st_size:
            stats["files_skipped"] += 1
            stats["files_done"] += 1
            continue
        try:
            fmt = sniff_format(file)
            if row:
                source_id = row["id"]
            else:
                source_id = conn.execute(
                    "INSERT INTO sources(path, filename, format, imported_at, mtime, size) VALUES (?,?,?,?,?,?)",
                    (str(file.resolve()), file.name, fmt, now_iso(), st.st_mtime, st.st_size)).lastrowid
            (pending_large if st.st_size > size_cap else pending_small).append((file, st, source_id, fmt))
        except Exception as exc:
            conn.rollback()
            stats["errors"].append(f"{file.name}: {exc}")
            stats["files_done"] += 1
    conn.commit()

    eff_workers = workers if workers is not None else min(4, os.cpu_count() or 1)
    if eff_workers > 1 and len(pending_small) >= 4:
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            inflight: dict = {}
            it = iter(pending_small)
            max_inflight = eff_workers * 2

            def refill() -> None:
                while len(inflight) < max_inflight:
                    try:
                        item = next(it)
                    except StopIteration:
                        return
                    f, st, sid, fmt = item
                    inflight[pool.submit(_parse_file_for_db, f, sid, fmt)] = item

            refill()
            while inflight:
                done, _ = wait(inflight.keys(), return_when=FIRST_COMPLETED)
                for fut in done:
                    file, st, source_id, _fmt = inflight.pop(fut)
                    try:
                        rows, cnames = fut.result()
                        channel_names.update(cnames)
                        before = conn.total_changes
                        for off in range(0, len(rows), batch):
                            conn.executemany(sql, rows[off:off + batch])
                        inserted = conn.total_changes - before
                        conn.execute("UPDATE sources SET message_count=?, mtime=?, size=?, imported_at=? WHERE id=?",
                                     (len(rows), st.st_mtime, st.st_size, now_iso(), source_id))
                        conn.commit()
                        stats["messages_read"] += len(rows)
                        stats["messages_inserted"] += inserted
                    except Exception as exc:
                        conn.rollback()
                        stats["errors"].append(f"{file.name}: {exc}")
                    stats["files_done"] += 1
                    report()
                refill()
    else:
        pending_large = pending_small + pending_large

    for file, st, source_id, fmt in pending_large:
        try:
            buffer: list[tuple] = []
            file_count = 0
            before = conn.total_changes
            for index, msg in enumerate(read_messages(file)):
                rec = _row_tuple(msg, source_id, index, fmt)
                if rec is None:
                    continue
                if msg.get("channel_name"):
                    channel_names[str(msg["channel_id"])] = msg["channel_name"]
                buffer.append(rec)
                file_count += 1
                if len(buffer) >= batch:
                    conn.executemany(sql, buffer)
                    buffer.clear()
            if buffer:
                conn.executemany(sql, buffer)
            inserted = conn.total_changes - before
            conn.execute("UPDATE sources SET message_count=?, mtime=?, size=?, imported_at=? WHERE id=?",
                         (file_count, st.st_mtime, st.st_size, now_iso(), source_id))
            conn.commit()
            stats["messages_read"] += file_count
            stats["messages_inserted"] += inserted
        except Exception as exc:
            conn.rollback()
            stats["errors"].append(f"{file.name}: {exc}")
        stats["files_done"] += 1
        report()

    conn.execute("INSERT INTO messages_fts(rowid, text, display_name, reply_excerpt) "
                 "SELECT rid, text, display_name, reply_excerpt FROM messages WHERE rid > ?", (start_rid,))
    refresh_aggregates(conn, channel_names)
    conn.commit()
    if progress:
        progress(dict(stats, finished=True))
    return stats


def refresh_aggregates(conn: sqlite3.Connection, channel_names: dict[str, str] | None = None) -> None:
    conn.execute(
        "INSERT INTO channels(id, name, message_count, user_count, first_ts, last_ts, fidelity) "
        "SELECT channel_id, channel_id, COUNT(*), COUNT(DISTINCT author_id), MIN(ts_epoch), MAX(ts_epoch), MAX(fidelity) "
        "FROM messages WHERE 1 GROUP BY channel_id "
        "ON CONFLICT(id) DO UPDATE SET message_count=excluded.message_count, user_count=excluded.user_count, "
        "first_ts=excluded.first_ts, last_ts=excluded.last_ts, fidelity=excluded.fidelity")
    for cid, name in (channel_names or {}).items():
        conn.execute("UPDATE channels SET name=? WHERE id=? AND name=id", (name, cid))
    conn.execute(
        "INSERT INTO users(user_id, display_name, username, message_count) "
        "SELECT author_id, MAX(display_name), MAX(username), COUNT(*) FROM messages WHERE 1 GROUP BY author_id "
        "ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name, "
        "username=excluded.username, message_count=excluded.message_count")


# --------------------------------------------------------------------------
# filters
# --------------------------------------------------------------------------
def _day_epoch(day: str, end: bool = False) -> float | None:
    value = parse_iso(day + "T00:00:00+00:00") if len(day) == 10 else parse_iso(day)
    if value is None:
        return None
    return value + 86400 if end and len(day) == 10 else value


def collection_condition(conn: sqlite3.Connection, collection_id: int) -> tuple[str, list]:
    """SQL fragment (alias ``m``) matching a collection's include/exclude rules."""
    inc, exc = [], []
    inc_p: list = []
    exc_p: list = []
    for item in conn.execute("SELECT item_type, item_id, mode FROM collection_items WHERE collection_id=?",
                             (collection_id,)):
        kind, value, target = item["item_type"], item["item_id"], inc if item["mode"] == "include" else exc
        params = inc_p if target is inc else exc_p
        if kind == "channel":
            target.append("m.channel_id=?"); params.append(value)
        elif kind == "user":
            target.append("m.author_id=?"); params.append(value)
        elif kind == "message":
            target.append("m.rid=?"); params.append(int(value))
        elif kind == "tag":
            target.append("(m.rid IN (SELECT rid FROM message_tags WHERE tag_id=?) OR "
                          "m.channel_id IN (SELECT channel_id FROM channel_tags WHERE tag_id=?))")
            params.extend([int(value), int(value)])
    sql = "1"
    params: list = []
    if inc:
        sql = "(" + " OR ".join(inc) + ")"
        params += inc_p
    if exc:
        sql += " AND NOT (" + " OR ".join(exc) + ")"
        params += exc_p
    return sql, params


def message_where(conn: sqlite3.Connection, f: dict) -> tuple[str, list]:
    """Build a WHERE clause (aliases m/u/c) from a filter dict."""
    conds: list[str] = []
    params: list = []

    def in_list(column: str, values: Iterable, negate: bool = False) -> None:
        values = list(values)
        if values:
            conds.append(f"{column} {'NOT ' if negate else ''}IN ({','.join('?' * len(values))})")
            params.extend(values)

    in_list("m.channel_id", f.get("channel_ids") or [])
    in_list("m.author_id", f.get("author_ids") or f.get("allow_user_ids") or [])
    in_list("m.author_id", f.get("exclude_user_ids") or [], negate=True)
    if f.get("collection_id"):
        sql, p = collection_condition(conn, int(f["collection_id"]))
        conds.append(f"({sql})"); params.extend(p)
    tag_ids = f.get("tag_ids") or ([f["tag_id"]] if f.get("tag_id") else [])
    for tag_id in tag_ids:
        conds.append("(m.rid IN (SELECT rid FROM message_tags WHERE tag_id=?) OR "
                     "m.channel_id IN (SELECT channel_id FROM channel_tags WHERE tag_id=?))")
        params.extend([int(tag_id), int(tag_id)])
    match = fts_query(f.get("q"))
    if match:
        conds.append("m.rid IN (SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?)")
        params.append(match)
    if f.get("date_from"):
        value = _day_epoch(f["date_from"])
        if value is not None:
            conds.append("m.ts_epoch >= ?"); params.append(value)
    if f.get("date_to"):
        value = _day_epoch(f["date_to"], end=True)
        if value is not None:
            conds.append("m.ts_epoch < ?"); params.append(value)
    if f.get("replies_only"):
        conds.append("(m.reply_to IS NOT NULL OR m.reply_excerpt IS NOT NULL)")
    if f.get("attachments_only"):
        conds.append("m.has_attachments=1")
    if f.get("starred_only"):
        conds.append("m.starred=1")
    if f.get("allowlisted_only"):
        conds.append("COALESCE(u.allowlisted,0)=1")
    mode = f.get("excluded", "any")
    if f.get("respect_exclusions"):
        mode = "hide"
    if mode == "only":
        conds.append(EXCLUDED_EXPR)
    elif mode == "hide":
        conds.append(f"NOT {EXCLUDED_EXPR}")
    return (" AND ".join(conds) if conds else "1"), params


def row_to_message(row: sqlite3.Row) -> dict:
    data = {k: row[k] for k in row.keys() if k not in ("attachments_json",)}
    data["attachments"] = json.loads(row["attachments_json"]) if row["attachments_json"] else []
    return data


def search_messages(conn: sqlite3.Connection, f: dict, page: int = 1, page_size: int = 100,
                    sort: str = "asc") -> dict:
    where, params = message_where(conn, f)
    page_size = max(1, min(int(page_size), 500))
    page = max(1, int(page))
    total = conn.execute(f"SELECT COUNT(*) {FROM_MSG} WHERE {where}", params).fetchone()[0]
    direction = "DESC" if sort == "desc" else "ASC"
    rows = conn.execute(
        f"SELECT m.*, (u.excluded=1 OR c.excluded=1) AS inherited_excluded, "
        f"(SELECT GROUP_CONCAT(t.name, ',') FROM message_tags mt JOIN tags t ON t.id=mt.tag_id WHERE mt.rid=m.rid) AS tag_names "
        f"{FROM_MSG} WHERE {where} "
        f"ORDER BY m.ts_epoch {direction}, m.seq_num {direction}, m.rid {direction} LIMIT ? OFFSET ?",
        params + [page_size, (page - 1) * page_size]).fetchall()
    items = []
    for row in rows:
        item = row_to_message(row)
        item["tags"] = row["tag_names"].split(",") if row["tag_names"] else []
        item.pop("tag_names", None)
        items.append(item)
    return {"total": total, "page": page, "page_size": page_size,
            "pages": max(1, -(-total // page_size)), "items": items}


def get_message(conn: sqlite3.Connection, rid: int) -> dict | None:
    row = conn.execute(f"SELECT m.* {FROM_MSG} WHERE m.rid=?", (rid,)).fetchone()
    if not row:
        return None
    msg = row_to_message(row)
    msg["scrubbed_preview"] = scrub(msg["text"])
    parent = None
    if msg["reply_to"]:
        parent = conn.execute("SELECT * FROM messages WHERE msg_id=?", (msg["reply_to"],)).fetchone()
    if parent is None and msg["reply_excerpt"]:
        parent = conn.execute(
            "SELECT * FROM messages WHERE channel_id=? AND key12=? AND ts_epoch<=? AND rid<>? "
            "ORDER BY ts_epoch DESC LIMIT 1",
            (msg["channel_id"], reply_key(scrub(msg["reply_excerpt"])), msg["ts_epoch"] or 0, rid)).fetchone()
    msg["parent"] = row_to_message(parent) if parent else None
    msg["tags"] = [r["name"] for r in conn.execute(
        "SELECT t.name FROM message_tags mt JOIN tags t ON t.id=mt.tag_id WHERE mt.rid=?", (rid,))]
    return msg


def message_context(conn: sqlite3.Connection, rid: int, radius: int = 15) -> dict | None:
    row = conn.execute("SELECT channel_id, ts_epoch, seq_num FROM messages WHERE rid=?", (rid,)).fetchone()
    if not row:
        return None
    before = conn.execute(
        "SELECT * FROM messages WHERE channel_id=? AND (ts_epoch, seq_num, rid) < (?,?,?) "
        "ORDER BY ts_epoch DESC, seq_num DESC, rid DESC LIMIT ?",
        (row["channel_id"], row["ts_epoch"], row["seq_num"], rid, radius)).fetchall()
    after = conn.execute(
        "SELECT * FROM messages WHERE channel_id=? AND (ts_epoch, seq_num, rid) >= (?,?,?) "
        "ORDER BY ts_epoch, seq_num, rid LIMIT ?",
        (row["channel_id"], row["ts_epoch"], row["seq_num"], rid, radius + 1)).fetchall()
    return {"anchor": rid, "items": [row_to_message(r) for r in reversed(before)] + [row_to_message(r) for r in after]}


# --------------------------------------------------------------------------
# listings & edits
# --------------------------------------------------------------------------
def stats(conn: sqlite3.Connection) -> dict:
    one = lambda sql: conn.execute(sql).fetchone()[0]
    return {"channels": one("SELECT COUNT(*) FROM channels"), "users": one("SELECT COUNT(*) FROM users"),
            "messages": one("SELECT COUNT(*) FROM messages"),
            "excluded_messages": one("SELECT COUNT(*) FROM messages WHERE excluded=1"),
            "excluded_users": one("SELECT COUNT(*) FROM users WHERE excluded=1"),
            "excluded_channels": one("SELECT COUNT(*) FROM channels WHERE excluded=1"),
            "starred": one("SELECT COUNT(*) FROM messages WHERE starred=1"),
            "tags": one("SELECT COUNT(*) FROM tags"), "collections": one("SELECT COUNT(*) FROM collections"),
            "exports": one("SELECT COUNT(*) FROM exports"), "sources": one("SELECT COUNT(*) FROM sources")}


def list_channels(conn: sqlite3.Connection, q: str = "", limit: int = 500) -> list[dict]:
    like = f"%{q.strip()}%"
    rows = conn.execute(
        "SELECT c.*, (SELECT GROUP_CONCAT(t.name, ',') FROM channel_tags ct JOIN tags t ON t.id=ct.tag_id "
        "WHERE ct.channel_id=c.id) AS tag_names FROM channels c WHERE c.name LIKE ? OR c.id LIKE ? OR c.category LIKE ? "
        "ORDER BY c.message_count DESC LIMIT ?", (like, like, like, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["tags"] = d.pop("tag_names").split(",") if d.get("tag_names") else []
        out.append(d)
    return out


def list_users(conn: sqlite3.Connection, q: str = "", page: int = 1, page_size: int = 100,
               flag: str = "") -> dict:
    like = f"%{q.strip()}%"
    extra = {"allowlisted": " AND allowlisted=1", "excluded": " AND excluded=1"}.get(flag, "")
    total = conn.execute(f"SELECT COUNT(*) FROM users WHERE (display_name LIKE ? OR username LIKE ? OR user_id LIKE ?){extra}",
                         (like, like, like)).fetchone()[0]
    rows = conn.execute(
        f"SELECT * FROM users WHERE (display_name LIKE ? OR username LIKE ? OR user_id LIKE ?){extra} "
        "ORDER BY message_count DESC LIMIT ? OFFSET ?",
        (like, like, like, page_size, (max(1, page) - 1) * page_size)).fetchall()
    return {"total": total, "page": page, "page_size": page_size, "items": [dict(r) for r in rows]}


def update_channel(conn: sqlite3.Connection, channel_id: str, **fields) -> None:
    allowed = {"name", "category", "notes", "excluded"}
    sets = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if sets:
        conn.execute(f"UPDATE channels SET {', '.join(k + '=?' for k in sets)} WHERE id=?",
                     [int(v) if k == "excluded" else v for k, v in sets.items()] + [channel_id])
        conn.commit()


def update_user(conn: sqlite3.Connection, user_id: str, **fields) -> None:
    allowed = {"allowlisted", "excluded", "notes", "display_name"}
    sets = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if sets:
        conn.execute(f"UPDATE users SET {', '.join(k + '=?' for k in sets)} WHERE user_id=?",
                     [int(v) if k in ("allowlisted", "excluded") else v for k, v in sets.items()] + [user_id])
        conn.commit()


def create_tag(conn: sqlite3.Connection, name: str, description: str = "") -> int:
    name = name.strip()
    if not name:
        raise ValueError("Tag name is required")
    conn.execute("INSERT OR IGNORE INTO tags(name, description) VALUES (?,?)", (name, description))
    conn.commit()
    return conn.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()[0]


def list_tags(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT t.*, (SELECT COUNT(*) FROM message_tags WHERE tag_id=t.id) AS messages, "
        "(SELECT COUNT(*) FROM channel_tags WHERE tag_id=t.id) AS channels FROM tags t ORDER BY name")]


def delete_tag(conn: sqlite3.Connection, tag_id: int) -> None:
    conn.execute("DELETE FROM message_tags WHERE tag_id=?", (tag_id,))
    conn.execute("DELETE FROM channel_tags WHERE tag_id=?", (tag_id,))
    conn.execute("DELETE FROM tags WHERE id=?", (tag_id,))
    conn.commit()


def set_channel_tag(conn: sqlite3.Connection, channel_id: str, tag_id: int, on: bool) -> None:
    if on:
        conn.execute("INSERT OR IGNORE INTO channel_tags VALUES (?,?)", (channel_id, tag_id))
    else:
        conn.execute("DELETE FROM channel_tags WHERE channel_id=? AND tag_id=?", (channel_id, tag_id))
    conn.commit()


def create_collection(conn: sqlite3.Connection, name: str, description: str = "") -> int:
    name = name.strip()
    if not name:
        raise ValueError("Collection name is required")
    conn.execute("INSERT OR IGNORE INTO collections(name, description, created_at) VALUES (?,?,?)",
                 (name, description, now_iso()))
    conn.commit()
    return conn.execute("SELECT id FROM collections WHERE name=?", (name,)).fetchone()[0]


def list_collections(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM collections ORDER BY name"):
        d = dict(r)
        d["items"] = [dict(i) for i in conn.execute(
            "SELECT item_type, item_id, mode FROM collection_items WHERE collection_id=?", (r["id"],))]
        where, params = collection_condition(conn, r["id"])
        d["message_count"] = conn.execute(f"SELECT COUNT(*) {FROM_MSG} WHERE {where}", params).fetchone()[0] \
            if d["items"] else 0
        out.append(d)
    return out


def delete_collection(conn: sqlite3.Connection, collection_id: int) -> None:
    conn.execute("DELETE FROM collection_items WHERE collection_id=?", (collection_id,))
    conn.execute("DELETE FROM collections WHERE id=?", (collection_id,))
    conn.commit()


def collection_item(conn: sqlite3.Connection, collection_id: int, item_type: str, item_id: str,
                    mode: str = "include", remove: bool = False) -> None:
    if item_type not in ("channel", "user", "tag", "message") or mode not in ("include", "exclude"):
        raise ValueError("Invalid collection item")
    if remove:
        conn.execute("DELETE FROM collection_items WHERE collection_id=? AND item_type=? AND item_id=?",
                     (collection_id, item_type, str(item_id)))
    else:
        conn.execute("INSERT OR REPLACE INTO collection_items VALUES (?,?,?,?)",
                     (collection_id, item_type, str(item_id), mode))
    conn.commit()


def bulk_messages(conn: sqlite3.Connection, action: str, rids: list[int] | None = None,
                  filters: dict | None = None, value: int | None = None) -> int:
    """Apply an action to explicit message IDs or to every message matching ``filters``."""
    if rids:
        marks = ",".join("?" * len(rids))
        target_sql, target_params = f"SELECT rid FROM messages WHERE rid IN ({marks})", list(rids)
    elif filters is not None:
        where, target_params = message_where(conn, filters)
        target_sql = f"SELECT m.rid {FROM_MSG} WHERE {where}"
    else:
        raise ValueError("Provide rids or filters")
    sub = f"rid IN ({target_sql})"
    before = conn.total_changes
    if action in ("star", "unstar"):
        conn.execute(f"UPDATE messages SET starred=? WHERE {sub}", [1 if action == "star" else 0] + target_params)
    elif action in ("exclude", "include"):
        conn.execute(f"UPDATE messages SET excluded=? WHERE {sub}", [1 if action == "exclude" else 0] + target_params)
    elif action == "tag":
        conn.execute(f"INSERT OR IGNORE INTO message_tags(rid, tag_id) SELECT rid, ? FROM messages WHERE {sub}",
                     [value] + target_params)
    elif action == "untag":
        conn.execute(f"DELETE FROM message_tags WHERE tag_id=? AND {sub}", [value] + target_params)
    elif action == "add_to_collection":
        conn.execute("INSERT OR REPLACE INTO collection_items(collection_id, item_type, item_id, mode) "
                     f"SELECT ?, 'message', CAST(rid AS TEXT), 'include' FROM messages WHERE {sub}",
                     [value] + target_params)
    elif action == "remove_from_collection":
        conn.execute("DELETE FROM collection_items WHERE collection_id=? AND item_type='message' "
                     f"AND item_id IN (SELECT CAST(rid AS TEXT) FROM messages WHERE {sub})", [value] + target_params)
    else:
        raise ValueError(f"Unknown bulk action: {action}")
    changed = conn.total_changes - before
    conn.commit()
    return changed


def record_export(conn: sqlite3.Connection, **fields) -> int:
    cols = ["name", "created_at", "output_dir", "notebook_path", "zip_path", "drive_dir", "mode",
            "model_id", "gpu_preset", "train_count", "val_count", "config_json"]
    fields.setdefault("created_at", now_iso())
    cur = conn.execute(f"INSERT INTO exports({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                       [fields.get(c) for c in cols])
    conn.commit()
    return cur.lastrowid


def list_exports(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM exports ORDER BY id DESC")]
