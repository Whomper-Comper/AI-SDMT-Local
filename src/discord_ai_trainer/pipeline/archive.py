"""Streaming reader for every Discord archive format this project understands.

Supported inputs (all yield the same canonical message dict, including ``.gz`` streams):

* ``embedded_json``   - HTML from Discord-Archiver (v1.2+ / v2.1) with ``#discord-archive-data``.
* ``legacy_html``     - older Discord-Archiver HTML (DOM only, synthetic IDs).
* ``compact_json``    - Discord-Archiver 2.1 ``compact`` / ``compact-cleaned`` JSON.
* ``converter_json``  - ``*_full.json`` / ``*_cleaned.json`` normalized JSON documents.
* ``normalized_jsonl``- Discord-Archiver 2.1 ``.jsonl`` / ``.ndjson`` normalized streams.
* ``markdown``        - Neurone/discord-archiver ``.md`` exports.
* ``by_user_jsonl``   - per-user JSONL produced by ``isolate_users``.

Canonical keys: id, channel_id, channel_name, author_id, display_name, username,
timestamp, edited_at, reply_to, reply_deleted, reply_excerpt, reply_author, text,
attachments, fidelity.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator
from urllib.parse import unquote

HEADER = re.compile(r"^## Message (\d{15,22})$")
FENCE = re.compile(r"^(`{3,})txt\s*$")
AUTHOR = re.compile(r"^By @(.+) \((.+)#(\d+) (\d{15,22})\)$")
REPLY = re.compile(r"^in reply to \[(\d+)\]\(#message-\d+\)$")
DELETED_REPLY = re.compile(r"^in reply to \*\*DELETED MESSAGE\*\* \((\d+)\)$")
ATTACHMENT = re.compile(r"^- \[(.+)\]\((.+)\)$")
AVATAR_USER = re.compile(r"/avatars/(\d{15,22})/")
EMBED_OPEN = b'id="discord-archive-data">'
SUFFIXES = (".md", ".html", ".htm", ".json", ".jsonl", ".ndjson")
PAIR_FILES = {"train.jsonl", "validation.jsonl"}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _effective_suffix(path: Path) -> str:
    name = path.name.lower()
    if name.endswith(".gz"):
        return Path(name[:-3]).suffix.lower()
    return path.suffix.lower()


def _stem_no_gz(path: Path) -> str:
    name = path.name
    if name.lower().endswith(".gz"):
        return Path(name[:-3]).stem
    return path.stem


def is_archive_file(path: Path) -> bool:
    return _effective_suffix(path) in SUFFIXES


def _open_text(path: Path, newline: str | None = None):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace", newline=newline)
    return path.open("r", encoding="utf-8", errors="replace", newline=newline)


def _open_binary(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rb")
    return path.open("rb")


def archive_files(root: Path) -> Iterator[Path]:
    root = Path(root)
    if root.is_file() and is_archive_file(root):
        yield root
    elif root.is_dir():
        yield from sorted(p for p in root.rglob("*")
                          if p.is_file() and is_archive_file(p)
                          and p.name.lower() not in PAIR_FILES
                          and p.name != "users.csv")
    else:
        raise FileNotFoundError(f"Expected archive file or folder: {root}")


def parse_iso(stamp: str | None) -> float | None:
    """Best-effort ISO/UTC timestamp -> epoch seconds."""
    if not stamp:
        return None
    try:
        value = stamp.replace(" UTC", "+00:00")
        if "T" not in value:
            value = value.replace(" ", "T", 1)
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def new_message(**over) -> dict:
    msg = {"id": None, "channel_id": "unknown", "channel_name": None, "author_id": None,
           "display_name": None, "username": None, "timestamp": None, "edited_at": None,
           "reply_to": None, "reply_deleted": False, "reply_excerpt": None,
           "reply_author": None, "text": "", "attachments": [], "fidelity": ""}
    msg.update(over)
    return msg


def sniff_format(path: Path) -> str:
    suffix = _effective_suffix(path)
    if suffix == ".md":
        return "markdown"
    if suffix in (".jsonl", ".ndjson"):
        return "by_user_jsonl"
    if suffix == ".json":
        head = _peek_json_header(path)
        if str(head.get("format") or "").startswith("compact"):
            return "compact_json"
        return "converter_json"
    # html: decide embedded vs legacy by scanning for the data block
    return "embedded_json" if find_embedded_block(path) is not None else "legacy_html"


# --------------------------------------------------------------------------
# Markdown (Neurone/discord-archiver)
# --------------------------------------------------------------------------
def parse_block(lines: list[str], channel_id: str) -> dict | None:
    heading = HEADER.fullmatch(lines[0].rstrip("\r\n"))
    if heading is None:
        return None
    msg = new_message(id=heading.group(1), channel_id=channel_id, fidelity="markdown")
    body: list[str] = []
    inside = finished_body = False
    body_fence = None
    in_attachments = False
    for raw in lines[1:]:
        line = raw.rstrip("\r\n")
        if inside:
            if line == body_fence:
                inside, finished_body = False, True
            else:
                body.append(raw)
            continue
        if not finished_body:
            fence = FENCE.fullmatch(line)
            if fence:
                inside, body_fence = True, fence.group(1)
                continue
            author = AUTHOR.fullmatch(line)
            if author:
                msg["display_name"] = author.group(1)
                msg["username"] = author.group(2)
                msg["author_id"] = author.group(4)
                continue
            if line.startswith("at *") and line.endswith("*"):
                msg["timestamp"] = line[len("at *"):-1]
                continue
            if line.startswith("**MODIFIED** last time at *") and line.endswith("*"):
                msg["edited_at"] = line[len("**MODIFIED** last time at *"):-1]
                continue
            reply = REPLY.fullmatch(line)
            deleted_reply = DELETED_REPLY.fullmatch(line)
            if reply or deleted_reply:
                msg["reply_to"] = (reply or deleted_reply).group(1)
                msg["reply_deleted"] = bool(deleted_reply)
                continue
        if line == "**Attachments:**":
            in_attachments = True
            continue
        if in_attachments:
            attachment = ATTACHMENT.fullmatch(line)
            if attachment:
                msg["attachments"].append({"name": attachment.group(1), "location": attachment.group(2)})
    if not msg["author_id"] or not msg["timestamp"]:
        return None
    msg["text"] = "".join(body).replace("\r\n", "\n").rstrip("\n")
    return msg


def read_markdown(path: Path) -> Iterator[dict]:
    block: list[str] = []
    fence: str | None = None
    channel_id = _stem_no_gz(path)
    with _open_text(path, newline="") as file:
        for raw in file:
            line = raw.rstrip("\r\n")
            if fence is not None:
                if line == fence:
                    fence = None
            else:
                header = HEADER.fullmatch(line)
                if header:
                    if block:
                        msg = parse_block(block, channel_id)
                        if msg:
                            yield msg
                    block = [raw]
                    continue
                opening = FENCE.fullmatch(line)
                if opening and block:
                    fence = opening.group(1)
            if block:
                block.append(raw)
    if block:
        msg = parse_block(block, channel_id)
        if msg:
            yield msg


# --------------------------------------------------------------------------
# Legacy HTML (no IDs)
# --------------------------------------------------------------------------
def html_timestamp(value: str, previous: datetime | None) -> datetime | None:
    value = value.strip()
    for fmt in ("%m/%d/%Y, %I:%M:%S %p", "%m/%d/%Y, %I:%M %p",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    if previous:
        for fmt in ("%I:%M %p", "%I:%M:%S %p"):
            try:
                t = datetime.strptime(value, fmt).time()
                combined = datetime.combine(previous.date(), t, tzinfo=timezone.utc)
                # Time-only stamps that go backwards mean the chat rolled past midnight.
                return combined + timedelta(days=1) if combined < previous else combined
            except ValueError:
                pass
    return None


def read_html(path: Path) -> Iterator[dict]:
    try:
        from lxml import etree
    except ImportError as exc:
        raise RuntimeError("HTML parsing needs 'lxml': pip install lxml") from exc

    channel = _stem_no_gz(path)
    prefix = hashlib.blake2b(str(path.resolve()).encode("utf-8"), digest_size=8).hexdigest()
    author_id: str | None = None
    author_name: str | None = None
    date: datetime | None = None
    index = 0
    with _open_binary(path) as stream:
        for _, element in etree.iterparse(stream, events=("end",), tag="div", html=True, encoding="utf-8"):
            if "chatlog__message-container" not in (element.get("class") or "").split():
                continue
            index += 1
            author = element.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' chatlog__author ')]")
            stamp = element.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' chatlog__timestamp ')]")
            if author:
                author_name = "".join(author[0].itertext()).strip()
                avatar = element.xpath(".//img[contains(concat(' ', normalize-space(@class), ' '), ' chatlog__avatar ')]")
                url = avatar[0].get("src", "") if avatar else ""
                found = AVATAR_USER.search(url)
                author_id = found.group(1) if found else "name-" + hashlib.blake2b(
                    (author_name or "unknown").encode("utf-8"), digest_size=8).hexdigest()
            if stamp:
                date = html_timestamp("".join(stamp[0].itertext()), date)
            elif date is not None:
                smalltime = element.xpath(".//div[contains(@style,'font-size:.6rem')]")
                if smalltime:
                    date = html_timestamp("".join(smalltime[0].itertext()), date)
            if not stamp and date is None:
                time_nodes = element.xpath(".//time[@datetime]")
                if time_nodes:
                    date = html_timestamp(time_nodes[0].get("datetime", ""), date)

            raw = element.get("data-content")
            if raw is not None:
                body = unquote(raw).strip()
            else:
                candidates = element.xpath("./div[not(contains(@class, 'reply-context'))]")
                body = " ".join(" ".join(x.itertext()) for x in candidates[-1:]).strip() if candidates else ""

            replies = element.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' reply-context ')]")
            reply_text = reply_author = None
            if replies:
                reply_node = replies[0]
                ref = reply_node.xpath(".//*[contains(concat(' ', normalize-space(@class), ' '), ' reply-author ')]")
                if ref:
                    reply_author = "".join(ref[0].itertext()).strip().lstrip("\u21aa ").strip()
                    reply_text = "".join(ref[0].tail or "").strip()
                else:
                    reply_text = " ".join(reply_node.itertext()).strip()

            attachments = []
            for x in element.xpath(".//img[contains(concat(' ', normalize-space(@class), ' '), ' chatlog__attachment-img ')] | "
                                   ".//a[contains(concat(' ', normalize-space(@class), ' '), ' chatlog__attachment-link ')]"):
                location = x.get("src") or x.get("href")
                if location:
                    attachments.append({"name": x.get("alt") or "".join(x.itertext()).strip() or "attachment",
                                        "location": location})

            if author_id and date:
                yield new_message(id=f"html-{prefix}-{index:012d}", channel_id=channel,
                                  author_id=author_id, display_name=author_name,
                                  timestamp=date.isoformat(), reply_excerpt=reply_text,
                                  reply_author=reply_author, text=body, attachments=attachments,
                                  fidelity="legacy_html")
            element.clear()
            parent = element.getparent()
            if parent is not None:
                while element.getprevious() is not None:
                    del parent[0]


# --------------------------------------------------------------------------
# Embedded JSON HTML (new Discord-Archiver)
# --------------------------------------------------------------------------
def find_embedded_block(path: Path) -> str | None:
    """Return the raw JSON text of the archive-data script block, or None.

    Reads in 4 MiB chunks so multi-GB archives never need to be fully loaded
    just to detect the block; only the JSON payload itself is held in memory.
    """
    chunk_size = 4 * 1024 * 1024
    tail = b""
    collecting = False
    parts: list[bytes] = []
    with _open_binary(path) as file:
        while True:
            chunk = file.read(chunk_size)
            if not chunk:
                break
            data = tail + chunk
            if not collecting:
                pos = data.find(EMBED_OPEN)
                if pos == -1:
                    tail = data[-len(EMBED_OPEN):]
                    continue
                collecting = True
                data = data[pos + len(EMBED_OPEN):]
                tail = b""
            end = data.find(b"</script>")
            if end != -1:
                parts.append(data[:end])
                return b"".join(parts).decode("utf-8", errors="replace")
            parts.append(data)
    if collecting:
        return b"".join(parts).decode("utf-8", errors="replace")
    return None


def discord_message(raw: dict, channel_id: str, channel_name: str | None, fidelity: str) -> dict | None:
    """Convert a raw Discord API message object into the canonical shape."""
    author = raw.get("author") or {}
    author_id = author.get("id")
    if not author_id:
        return None
    ref = raw.get("referenced_message") or {}
    ref_author = ref.get("author") or {}
    reference = raw.get("message_reference") or {}
    reply_to = reference.get("message_id") or ref.get("id")
    reply_excerpt = ref.get("content") if ref else None
    attachments = [{"name": a.get("filename") or "attachment", "location": a.get("url")}
                   for a in raw.get("attachments") or [] if a.get("url")]
    return new_message(
        id=raw.get("id"), channel_id=str(raw.get("channel_id") or channel_id),
        channel_name=channel_name, author_id=str(author_id),
        display_name=author.get("global_name") or author.get("username"),
        username=author.get("username"), timestamp=raw.get("timestamp"),
        edited_at=raw.get("edited_timestamp"), reply_to=str(reply_to) if reply_to else None,
        reply_deleted=bool(reply_to and not ref), reply_excerpt=reply_excerpt,
        reply_author=ref_author.get("global_name") or ref_author.get("username"),
        text=raw.get("content") or "", attachments=attachments, fidelity=fidelity)


def read_embedded(path: Path) -> Iterator[dict]:
    block = find_embedded_block(path)
    if block is None:
        raise ValueError(f"No discord-archive-data block in {path}")
    payload = json.loads(block)
    channel = payload.get("channel") or {}
    channel_id = str(channel.get("id") or _stem_no_gz(path))
    channel_name = channel.get("name")
    for raw in payload.get("messages") or []:
        msg = discord_message(raw, channel_id, channel_name, "embedded_json")
        if msg:
            yield msg


# --------------------------------------------------------------------------
# Rust/WASM v2.1 & converter JSON (low-RAM streaming over "messages": [ ... ])
# --------------------------------------------------------------------------
def _peek_json_header(path: Path, limit: int = 65536) -> dict:
    """Best-effort read of top-level metadata fields appearing before `"messages"`."""
    try:
        with _open_text(path) as file:
            prefix = file.read(limit)
    except OSError:
        return {}
    meta: dict = {}
    fmt_m = re.search(r'"format"\s*:\s*"([^"]+)"', prefix)
    if fmt_m:
        meta["format"] = fmt_m.group(1)
    chan_m = re.search(r'"channel"\s*:\s*(\{[^{}]*\})', prefix)
    if chan_m:
        try:
            meta["channel"] = json.loads(chan_m.group(1))
        except json.JSONDecodeError:
            pass
    return meta


def _iter_json_array(path: Path, key: str = "messages", chunk_size: int = 2 * 1024 * 1024) -> Iterator[dict]:
    """Stream object items from a top-level JSON array without loading the whole file."""
    decoder = json.JSONDecoder()
    needle = f'"{key}"'
    buf = ""
    eof = False
    with _open_text(path) as file:
        # Locate `"messages"` followed by `:` and `[`
        pos = -1
        while True:
            idx = buf.find(needle)
            if idx != -1:
                colon = buf.find(":", idx + len(needle))
                if colon != -1:
                    bracket = buf.find("[", colon + 1)
                    if bracket != -1:
                        pos = bracket + 1
                        break
            chunk = file.read(chunk_size)
            if not chunk:
                return
            buf = (buf[-len(needle) - 32:] if len(buf) > len(needle) + 32 else buf) + chunk

        buf = buf[pos:]
        i = 0
        n = len(buf)
        while True:
            while True:
                while i < n and buf[i] in " \t\r\n,":
                    i += 1
                if i < n:
                    break
                if eof:
                    return
                chunk = file.read(chunk_size)
                if not chunk:
                    eof = True
                    return
                buf = chunk
                n = len(buf)
                i = 0
            if buf[i] == "]":
                return
            while True:
                try:
                    obj, end = decoder.raw_decode(buf, i)
                    i = end
                    if isinstance(obj, dict):
                        yield obj
                    break
                except json.JSONDecodeError:
                    if eof:
                        raise
                    chunk = file.read(chunk_size)
                    if not chunk:
                        eof = True
                    else:
                        buf = buf[i:] + chunk
                        n = len(buf)
                        i = 0


def _decode_normalized_item(item: dict, index: int, default_channel: str, default_channel_name: str | None,
                            prev_dt: datetime | None, fidelity: str) -> tuple[dict, datetime | None]:
    author = item.get("author") or {}
    author_id = author.get("id") or ("name-" + hashlib.blake2b(
        (author.get("display_name") or "unknown").encode("utf-8"), digest_size=8).hexdigest())
    reply = item.get("reply") or {}
    reply_author = (reply.get("author") or {}).get("display_name")
    source = item.get("source") or {}
    src_file = source.get("file") or ""
    src_stem = Path(src_file.replace("\\", "/")).stem if src_file else None
    channel_id = str(item.get("channel_id") or src_stem or default_channel)
    channel_name = default_channel_name or (src_stem if not item.get("channel_id") else None)
    mid = item.get("id") or f"conv-{channel_id}-{source.get('index', index):012d}"
    timestamp = item.get("timestamp")
    if timestamp:
        epoch = parse_iso(timestamp)
        if epoch is not None:
            prev_dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    elif item.get("timestamp_display"):
        parsed = html_timestamp(item["timestamp_display"], prev_dt)
        if parsed is not None:
            prev_dt = parsed
            timestamp = parsed.isoformat()
    attachments = [{"name": a.get("filename") or a.get("name") or "attachment",
                    "location": a.get("url") or a.get("location")}
                   for a in item.get("attachments") or [] if isinstance(a, dict)]
    return new_message(
        id=str(mid), channel_id=channel_id, channel_name=channel_name, author_id=str(author_id),
        display_name=author.get("display_name"), username=author.get("username"),
        timestamp=timestamp, edited_at=item.get("edited_timestamp"),
        reply_to=reply.get("message_id"), reply_deleted=bool(reply.get("unavailable")),
        reply_excerpt=reply.get("content"), reply_author=reply_author,
        text=item.get("content") or "", attachments=attachments, fidelity=fidelity), prev_dt


def _decode_compact_item(item: dict, index: int, default_channel: str, default_channel_name: str | None,
                         prev_dt: datetime | None) -> tuple[dict, datetime | None]:
    """Decode a Discord-Archiver v2.1 compact JSON message record (keys i, h, a, t, c, r, m)."""
    a = item.get("a") or []
    raw_uid = a[0] if len(a) > 0 else None
    display_name = a[1] if len(a) > 1 else None
    username = a[2] if len(a) > 2 else None
    author_id = str(raw_uid) if raw_uid else ("name-" + hashlib.blake2b(
        (display_name or "unknown").encode("utf-8"), digest_size=8).hexdigest())
    channel_id = str(item.get("h") or default_channel)
    mid = item.get("i") or f"compact-{channel_id}-{index:012d}"
    timestamp = None
    raw_t = item.get("t")
    if raw_t:
        epoch = parse_iso(raw_t)
        if epoch is not None:
            prev_dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
            timestamp = raw_t
        else:
            parsed = html_timestamp(raw_t, prev_dt)
            if parsed is not None:
                prev_dt = parsed
                timestamp = parsed.isoformat()
    r = item.get("r") or {}
    r_a = r.get("a") or []
    reply_author = (r_a[1] if len(r_a) > 1 else (r_a[0] if r_a else None)) if isinstance(r_a, list) else None
    m = item.get("m") or {}
    attachments = [{"name": att.get("filename") or att.get("name") or "attachment",
                    "location": att.get("url") or att.get("location")}
                   for att in (m.get("a") or []) if isinstance(att, dict)]
    return new_message(
        id=str(mid), channel_id=channel_id, channel_name=default_channel_name, author_id=author_id,
        display_name=display_name, username=username, timestamp=timestamp,
        reply_to=str(r["i"]) if r.get("i") else None, reply_deleted=bool(r.get("u")),
        reply_excerpt=r.get("c"), reply_author=reply_author,
        text=item.get("c") or "", attachments=attachments, fidelity="compact_json"), prev_dt


def read_converter_json(path: Path) -> Iterator[dict]:
    meta = _peek_json_header(path)
    doc_chan = meta.get("channel") or {}
    default_channel = str(doc_chan.get("id") or _stem_no_gz(path))
    default_channel_name = doc_chan.get("name")
    is_compact_doc = str(meta.get("format") or "").startswith("compact")
    prev_dt: datetime | None = None
    for index, item in enumerate(_iter_json_array(path, "messages"), start=1):
        if is_compact_doc or (isinstance(item.get("a"), list) and "author" not in item):
            msg, prev_dt = _decode_compact_item(item, index, default_channel, default_channel_name, prev_dt)
        else:
            msg, prev_dt = _decode_normalized_item(
                item, index, default_channel, default_channel_name, prev_dt, "converter_json")
        yield msg


# --------------------------------------------------------------------------
# Per-user JSONL and v2.1 Normalized JSONL/NDJSON
# --------------------------------------------------------------------------
def read_jsonl(path: Path) -> Iterator[dict]:
    default_channel = _stem_no_gz(path)
    prev_dt: datetime | None = None
    with _open_text(path) as file:
        for index, line in enumerate(file, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or "prompt" in row:
                return  # training pair file, not messages
            if isinstance(row.get("author"), dict) and "author_id" not in row:
                msg, prev_dt = _decode_normalized_item(row, index, default_channel, None, prev_dt, "normalized_jsonl")
                yield msg
                continue
            if isinstance(row.get("a"), list) and "author_id" not in row:
                msg, prev_dt = _decode_compact_item(row, index, default_channel, None, prev_dt)
                yield msg
                continue
            if not row.get("author_id") or row.get("timestamp") is None:
                continue
            msg = new_message(**{k: row[k] for k in row if k in new_message()})
            msg["fidelity"] = row.get("fidelity") or "by_user_jsonl"
            msg["text"] = msg.get("text") or ""
            msg["attachments"] = msg.get("attachments") or []
            yield msg


# --------------------------------------------------------------------------
# dispatch
# --------------------------------------------------------------------------
def read_messages(path: Path) -> Iterator[dict]:
    path = Path(path)
    kind = sniff_format(path)
    if kind == "markdown":
        yield from read_markdown(path)
    elif kind == "legacy_html":
        yield from read_html(path)
    elif kind == "embedded_json":
        yield from read_embedded(path)
    elif kind in ("converter_json", "compact_json"):
        yield from read_converter_json(path)
    else:
        yield from read_jsonl(path)


def iter_messages(root: Path) -> Iterator[dict]:
    for file in archive_files(root):
        yield from read_messages(file)
