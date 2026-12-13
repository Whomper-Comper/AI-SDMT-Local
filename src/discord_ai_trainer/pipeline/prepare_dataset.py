"""Convert Markdown or Discord HTML into prompt/completion reply pairs.

Two sequential streaming passes; disk-backed SQLite parent lookups. No whole
archive or all-message dictionary in RAM. Run with permission to train on the data.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from collections import Counter, deque
from datetime import datetime, timezone
from pathlib import Path

from .archive import archive_files, read_messages

SYSTEM = (
    "You are a small AI chat participant in a Discord-style group conversation. "
    "Reply naturally, briefly, and in the conversation's language. "
    "You are not a real server member; do not invent personal information."
)
URL = re.compile(r"https?://[^\s<>]+", re.I)
EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b")
MENTION = re.compile(r"@[^\n@]{1,80}? \([^\n()]{1,60}#\d{1,4} \d{15,22}\)")
RAW_MENTION = re.compile(r"<@!?\d{15,22}>")
TOKEN = re.compile(r"(?i)\b(?:mfa\.[a-z0-9_-]{20,}|[a-z0-9_-]{20,}\.[a-z0-9_-]{6,}\.[a-z0-9_-]{20,})\b")


def scrub(text: str, max_chars: int = 320) -> str:
    """Redact common identifying material; not a full privacy guarantee."""
    text = TOKEN.sub("[SECRET]", text)
    text = EMAIL.sub("[EMAIL]", text)
    text = URL.sub("[LINK]", text)
    text = MENTION.sub("@member", text)
    text = RAW_MENTION.sub("@member", text)
    text = text.replace("@everyone", "@group").replace("@here", "@group")
    return text.strip()[:max_chars].strip()


def time_seconds(stamp: str) -> float | None:
    try:
        return datetime.fromisoformat(stamp.replace(" UTC", "+00:00").replace(" ", "T", 1)).timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def date_bucket(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).strftime("%Y-%m-%d")


def stable_sample(key: str, rate: float) -> bool:
    if rate >= 1:
        return True
    h = hashlib.blake2b(key.encode(), digest_size=8).digest()
    return int.from_bytes(h, "big") / 2**64 < rate


def split_for(channel: str, timestamp: float, percent: float, forced_channels: set[str]) -> str:
    if channel in forced_channels:
        return "validation"
    if percent <= 0:
        return "train"
    # Split by channel/day, NOT by individual pair, to reduce neighbor leakage.
    key = channel + ":" + date_bucket(timestamp)
    return "validation" if stable_sample(key, percent / 100) else "train"


def load_allowlist(path: Path | None) -> set[str] | None:
    if path is None:
        return None
    return {line.strip() for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")}


def format_context(messages: list[dict], char_budget: int = 780) -> str:
    """Last messages, oldest-to-newest, with ephemeral aliases instead of user IDs."""
    chosen: list[dict] = []
    remaining = char_budget
    for m in reversed(messages):
        available = remaining - 24
        if available <= 0:
            break
        excerpt = m["text"][-available:]  # keep ends of long responses
        if not excerpt:
            continue
        chosen.append({**m, "text": excerpt})
        remaining -= len(excerpt) + 24
    chosen.reverse()
    aliases: dict[str, int] = {}
    parts = []
    for m in chosen:
        uid = m["author_id"]
        if uid not in aliases:
            aliases[uid] = len(aliases) + 1
        parts.append(f"[Member {aliases[uid]}]: {m['text']}")
    return "Conversation:\n" + "\n".join(parts) + "\n\nWrite a natural reply (text only):"


def reply_key(text: str) -> str:
    # Excerpts in this HTML exporter have no Discord ID; key their opening words.
    return re.sub(r"\s+", " ", text.casefold()).strip()[:12]


def reply_excerpt_match(parent: str, excerpt: str) -> bool:
    normalized_parent = re.sub(r"\s+", " ", parent.casefold()).strip()
    normalized_excerpt = re.sub(r"\s+", " ", excerpt.casefold()).strip()
    return bool(normalized_excerpt and (normalized_parent.startswith(normalized_excerpt)
                                      or normalized_excerpt == normalized_parent))


def init_index(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(str(path))
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("PRAGMA temp_store=FILE")
    db.execute("PRAGMA cache_size=-4096")  # 4 MiB SQLite page cache
    db.execute("CREATE TABLE messages (id TEXT PRIMARY KEY, channel TEXT NOT NULL, author TEXT NOT NULL, ts REAL NOT NULL, text TEXT NOT NULL, display_name TEXT, key12 TEXT)")
    db.execute("CREATE INDEX idx_excerpt ON messages(channel, key12, ts)")
    return db


def index_messages(db: sqlite3.Connection, files: list[Path], max_chars: int, allow: set[str] | None, counts: Counter) -> None:
    buffer: list[tuple] = []
    for file in files:
        for msg in read_messages(file):
            counts["parsed"] += 1
            if allow is not None and msg["author_id"] not in allow:
                counts["not_allowed"] += 1
                continue
            ts = time_seconds(msg["timestamp"])
            if ts is None:
                counts["bad_timestamp"] += 1
                continue
            clean = scrub(msg["text"], max_chars)
            if len(clean) < 2:
                continue
            buffer.append((msg["id"], msg["channel_id"], msg["author_id"], ts, clean, msg.get("display_name"), reply_key(clean)))
            if len(buffer) >= 1000:
                db.executemany("INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", buffer)
                db.commit()
                buffer.clear()
        print(f"Indexed {file.name}", flush=True)
    if buffer:
        db.executemany("INSERT OR IGNORE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", buffer)
        db.commit()
    counts["indexed"] = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]


def lookup_parent(db: sqlite3.Connection, msg: dict) -> dict | None:
    reply_to = msg.get("reply_to")
    if not reply_to or msg.get("reply_deleted"):
        return None
    row = db.execute("SELECT channel, author, ts, text FROM messages WHERE id=?", (reply_to,)).fetchone()
    if not row or row[0] != msg["channel_id"]:
        return None
    return {"channel_id": row[0], "author_id": row[1], "ts": row[2], "text": row[3]}




def lookup_html_parent(db: sqlite3.Connection, msg: dict, ts: float) -> dict | None:
    excerpt = scrub(msg.get("reply_excerpt") or "", 320)
    key = reply_key(excerpt)
    if len(key) < 12:
        return None  # Avoid vague matches like 'yes' or 'ok'.
    # The HTML has reply previews but no true parent message ID. Match only if
    # the preview and (when present) display name agree with an older message.
    rows = db.execute("SELECT channel, author, ts, text, display_name FROM messages "
                      "WHERE channel=? AND key12=? AND ts<=? ORDER BY ts DESC LIMIT 40",
                      (msg["channel_id"], key, ts)).fetchall()
    parent_name = (msg.get("reply_author") or "").casefold().strip()
    for row in rows:
        if (parent_name and (row[4] or "").casefold().strip() != parent_name):
            continue
        if row[1] == msg["author_id"] or not reply_excerpt_match(row[3], excerpt):
            continue
        return {"channel_id": row[0], "author_id": row[1], "ts": row[2], "text": row[3]}
    return None


def build_pairs(db: sqlite3.Connection, files: list[Path], args: argparse.Namespace, counts: Counter) -> None:
    outputs = {split: (args.output / f"{split}.jsonl").open("w", encoding="utf-8")
               for split in ("train", "validation")}
    try:
        for file in files:
            history: deque[dict] = deque(maxlen=args.context)
            last_ts: float | None = None
            last_day: str | None = None
            for msg in read_messages(file):
                if args.allow_users is not None and msg["author_id"] not in args.allow_users:
                    history.clear()
                    last_ts = None
                    continue
                ts = time_seconds(msg["timestamp"])
                if ts is None:
                    history.clear()
                    last_ts = None
                    continue
                day = date_bucket(ts)
                if (last_ts is not None and (ts < last_ts or ts - last_ts > args.max_gap_minutes * 60)) or day != last_day:
                    history.clear()
                last_ts, last_day = ts, day
                clean = scrub(msg["text"], args.max_chars)
                if len(clean) < 2:
                    continue
                item = {"author_id": msg["author_id"], "text": clean, "ts": ts}
                target_split = split_for(msg["channel_id"], ts, args.validation_percent, args.validation_channels)
                has_explicit_reply = bool(msg.get("reply_to") or msg.get("reply_excerpt"))
                parent = (lookup_parent(db, msg) if msg.get("reply_to") else
                          lookup_html_parent(db, msg, ts) if msg.get("reply_excerpt") else None)
                context: list[dict] = []
                pair_type = ""
                if has_explicit_reply and args.mode != "adjacent":
                    # For explicitly linked replies, do NOT silently pair with an unrelated nearby message.
                    if (parent is not None and parent["author_id"] != msg["author_id"]
                            and parent["ts"] <= ts
                            and split_for(msg["channel_id"], parent["ts"], args.validation_percent, args.validation_channels) == target_split):
                        context = [parent]
                        pair_type = "reply"
                    else:
                        counts["missing_or_filtered_parent"] += 1
                elif (args.mode == "adjacent" or (args.mode == "hybrid" and not has_explicit_reply)) and history and history[-1]["author_id"] != msg["author_id"]:
                    context = list(history)
                    pair_type = "adjacent"
                if args.mode == "reply" and pair_type != "reply":
                    context = []
                if (context and (args.target_user_id is None or args.target_user_id == msg["author_id"])
                        and stable_sample(msg["id"], args.sample_rate)):
                    prompt = [{"role": "system", "content": SYSTEM},
                              {"role": "user", "content": format_context(context, args.context_chars)}]
                    # Prompt-completion records: model loss can be limited to the assistant reply.
                    record = {"prompt": prompt, "completion": [{"role": "assistant", "content": clean}], "pair_type": pair_type}
                    outputs[target_split].write(json.dumps(record, ensure_ascii=False) + "\n")
                    counts[target_split] += 1
                    counts[f"{pair_type}_pairs"] += 1
                history.append(item)
            print(f"Converted {file.name}", flush=True)
    finally:
        for handle in outputs.values():
            handle.close()


def main():
    ap = argparse.ArgumentParser(description="Discord Markdown/HTML => reply pairs, low RAM")
    ap.add_argument("--input", type=Path, required=True, help="Archive folder, .md, or .html/.htm file")
    ap.add_argument("--output", type=Path, required=True, help="New or empty output folder")
    ap.add_argument("--mode", choices=("reply", "hybrid", "adjacent"), default="hybrid",
                    help="reply: actual references only; hybrid: references + nearby non-replies; adjacent: chronological pairs only")
    ap.add_argument("--target-user-id", help="Only learn replies authored by this consenting user")
    ap.add_argument("--allow-users-file", type=Path, help="One consenting user ID per line (filters parents AND targets)")
    ap.add_argument("--context", type=int, default=3)
    ap.add_argument("--max-gap-minutes", type=float, default=5.0)
    ap.add_argument("--max-chars", type=int, default=320)
    ap.add_argument("--context-chars", type=int, default=780)
    ap.add_argument("--validation-percent", type=float, default=5.0, help="Channel/day held-out percentage")
    ap.add_argument("--validation-channel", action="append", default=[], help="Explicitly hold out entire channel")
    ap.add_argument("--sample-rate", type=float, default=1.0)
    ap.add_argument("--keep-index", action="store_true", help="Keep temporary disk SQLite index for inspection")
    args = ap.parse_args()
    if not (0 < args.sample_rate <= 1 and 0 <= args.validation_percent < 100
            and args.context >= 1 and args.max_gap_minutes > 0 and args.max_chars >= 10 and args.context_chars >= 60):
        ap.error("Invalid sampling, validation, context, or length settings")
    if args.output.exists() and any(args.output.iterdir()):
        ap.error("Output directory must be new/empty (index and dataset are regenerated)")
    args.output.mkdir(parents=True, exist_ok=True)
    args.allow_users = load_allowlist(args.allow_users_file)
    if args.allow_users is not None and not args.allow_users:
        ap.error("Allowlist is empty")
    args.validation_channels = set(args.validation_channel)
    files = list(archive_files(args.input))  # only file paths, not message content
    if not files:
        ap.error("No Markdown/HTML archive files found")
    counts = Counter()
    index_path = args.output / "reply_index.sqlite3"
    db = init_index(index_path)
    try:
        print("Pass 1/2: indexing reply parents on disk...", flush=True)
        index_messages(db, files, args.max_chars, args.allow_users, counts)
        print("Pass 2/2: generating reply/adjacent training pairs...", flush=True)
        build_pairs(db, files, args, counts)
    finally:
        db.close()
    if not args.keep_index:
        index_path.unlink(missing_ok=True)
    print(json.dumps({k: counts[k] for k in ("parsed", "indexed", "reply_pairs", "adjacent_pairs", "train", "validation", "missing_or_filtered_parent")}, indent=2))
    if not counts["train"]:
        raise SystemExit("No training pairs. Try --validation-percent 0, --mode hybrid, or check data/filters.")


CATALOG_DEFAULTS = {
    "mode": "hybrid", "context": 3, "max_gap_minutes": 5.0, "max_chars": 320, "context_chars": 780,
    "validation_percent": 5.0, "validation_channels": [], "sample_rate": 1.0,
    "target_user_id": None, "respect_exclusions": True, "starred_only": False,
}


def build_dataset_from_catalog(conn: sqlite3.Connection, output_dir: Path, config: dict | None = None) -> dict:
    """Build train/validation JSONL straight from the SQLite catalog.

    ``config`` accepts the scope filters understood by ``storage.db.message_where``
    (channel_ids, collection_id, allow_user_ids, exclude_user_ids, tag_ids, date_from,
    date_to) plus the pairing options in ``CATALOG_DEFAULTS``.  ``starred_only`` and
    ``target_user_id`` restrict *targets* only; context messages come from the scope.
    """
    from ..storage.db import FROM_MSG, message_where

    cfg = {**CATALOG_DEFAULTS, **(config or {})}
    if cfg["mode"] not in ("reply", "hybrid", "adjacent"):
        raise ValueError("mode must be reply, hybrid or adjacent")
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    scope_filters = {k: cfg.get(k) for k in ("channel_ids", "collection_id", "allow_user_ids", "exclude_user_ids",
                                             "tag_ids", "date_from", "date_to", "respect_exclusions")}
    where, scope_params = message_where(conn, scope_filters)
    max_chars, mode = int(cfg["max_chars"]), cfg["mode"]
    forced = set(cfg["validation_channels"] or [])
    counts: Counter = Counter()
    channels_seen: set[str] = set()
    users_seen: set[str] = set()
    parent_by_id = conn.cursor()
    html_cursor = conn.cursor()

    def parent_from_row(row) -> dict | None:
        clean = scrub(row["text"], max_chars)
        if len(clean) < 2 or row["ts_epoch"] is None:
            return None
        return {"channel_id": row["channel_id"], "author_id": row["author_id"], "ts": row["ts_epoch"], "text": clean,
                "display_name": row["display_name"]}

    def lookup_id_parent(msg) -> dict | None:
        if not msg["reply_to"] or msg["reply_deleted"]:
            return None
        row = parent_by_id.execute(f"SELECT m.* {FROM_MSG} WHERE m.msg_id=? AND ({where})",
                                   [msg["reply_to"]] + scope_params).fetchone()
        if not row or row["channel_id"] != msg["channel_id"]:
            return None
        return parent_from_row(row)

    def lookup_excerpt_parent(msg, ts: float) -> dict | None:
        excerpt = scrub(msg["reply_excerpt"] or "", 320)
        key = reply_key(excerpt)
        if len(key) < 12:
            return None
        rows = html_cursor.execute(
            f"SELECT m.* {FROM_MSG} WHERE m.channel_id=? AND m.key12=? AND m.ts_epoch<=? AND ({where}) "
            "ORDER BY m.ts_epoch DESC LIMIT 40", [msg["channel_id"], key, ts] + scope_params).fetchall()
        parent_name = (msg["reply_author"] or "").casefold().strip()
        for row in rows:
            if parent_name and (row["display_name"] or "").casefold().strip() != parent_name:
                continue
            clean = scrub(row["text"], max_chars)
            if row["author_id"] == msg["author_id"] or not reply_excerpt_match(clean, excerpt):
                continue
            return parent_from_row(row)
        return None

    outputs = {s: (output_dir / f"{s}.jsonl").open("w", encoding="utf-8") for s in ("train", "validation")}
    try:
        history: deque[dict] = deque(maxlen=int(cfg["context"]))
        current_key = None
        last_ts: float | None = None
        last_day: str | None = None
        cursor = conn.execute(f"SELECT m.* {FROM_MSG} WHERE {where} ORDER BY m.channel_id, m.grp, m.seq_num, m.rid",
                              scope_params)
        for msg in cursor:
            counts["parsed"] += 1
            key = (msg["channel_id"], msg["grp"])
            ts = msg["ts_epoch"]
            if key != current_key:
                current_key, last_ts, last_day = key, None, None
                history.clear()
            if ts is None:
                history.clear()
                last_ts = None
                continue
            day = date_bucket(ts)
            if (last_ts is not None and (ts < last_ts or ts - last_ts > cfg["max_gap_minutes"] * 60)) or day != last_day:
                history.clear()
            last_ts, last_day = ts, day
            clean = scrub(msg["text"], max_chars)
            if len(clean) < 2:
                continue
            item = {"author_id": msg["author_id"], "text": clean, "ts": ts}
            target_split = split_for(msg["channel_id"], ts, cfg["validation_percent"], forced)
            has_explicit_reply = bool(msg["reply_to"] or msg["reply_excerpt"])
            parent = (lookup_id_parent(msg) if msg["reply_to"] else
                      lookup_excerpt_parent(msg, ts) if msg["reply_excerpt"] else None)
            context: list[dict] = []
            pair_type = ""
            if has_explicit_reply and mode != "adjacent":
                if (parent is not None and parent["author_id"] != msg["author_id"] and parent["ts"] <= ts
                        and split_for(msg["channel_id"], parent["ts"], cfg["validation_percent"], forced) == target_split):
                    context, pair_type = [parent], "reply"
                else:
                    counts["missing_or_filtered_parent"] += 1
            elif (mode == "adjacent" or (mode == "hybrid" and not has_explicit_reply)) and history \
                    and history[-1]["author_id"] != msg["author_id"]:
                context, pair_type = list(history), "adjacent"
            if mode == "reply" and pair_type != "reply":
                context = []
            wanted = (cfg["target_user_id"] is None or cfg["target_user_id"] == msg["author_id"]) and \
                     (not cfg["starred_only"] or msg["starred"])
            if context and wanted and stable_sample(msg["msg_id"], float(cfg["sample_rate"])):
                prompt = [{"role": "system", "content": SYSTEM},
                          {"role": "user", "content": format_context(context, int(cfg["context_chars"]))}]
                record = {"prompt": prompt, "completion": [{"role": "assistant", "content": clean}],
                          "pair_type": pair_type}
                outputs[target_split].write(json.dumps(record, ensure_ascii=False) + "\n")
                counts[target_split] += 1
                counts[f"{pair_type}_pairs"] += 1
                channels_seen.add(msg["channel_id"])
                users_seen.add(msg["author_id"])
            history.append(item)
    finally:
        for handle in outputs.values():
            handle.close()
    result = {k: counts[k] for k in ("parsed", "reply_pairs", "adjacent_pairs", "train", "validation",
                                     "missing_or_filtered_parent")}
    result["channels_included"] = len(channels_seen)
    result["users_included"] = len(users_seen)
    return result


if __name__ == "__main__":
    main()

