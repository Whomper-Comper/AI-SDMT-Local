"""Extract per-user JSONL from 1M+ Discord HTML or Markdown messages.

Usage: python isolate_users.py --input data/archive --output data/by_user
       python isolate_users.py --input data/archive --output data/alice --user-id 123456789012345678
"""
from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, OrderedDict
from pathlib import Path

from .archive import iter_messages


class FilePool:
    """Keep at most N user files open; makes thousands of authors manageable."""

    def __init__(self, root: Path, maximum: int = 64):
        self.root = root
        self.maximum = maximum
        self.handles: OrderedDict[str, object] = OrderedDict()

    def write(self, user_id: str, line: str) -> None:
        if user_id in self.handles:
            handle = self.handles.pop(user_id)
        else:
            if len(self.handles) >= self.maximum:
                _, oldest = self.handles.popitem(last=False)
                oldest.close()
            handle = (self.root / f"{user_id}.jsonl").open("a", encoding="utf-8")
        self.handles[user_id] = handle
        handle.write(line + "\n")

    def close(self):
        for handle in self.handles.values():
            handle.close()
        self.handles.clear()


def main():
    ap = argparse.ArgumentParser(description="Isolate Discord messages by author ID")
    ap.add_argument("--input", type=Path, required=True, help="Folder with .md/.html or a single .html/.md file")
    ap.add_argument("--output", type=Path, required=True, help="New/empty output directory")
    ap.add_argument("--user-id", action="append", default=[], help="Optional specific ID (repeat for multiple)")
    ap.add_argument("--max-open", type=int, default=64)
    args = ap.parse_args()
    if args.max_open < 1:
        ap.error("--max-open must be >= 1")
    if args.output.exists() and any(args.output.iterdir()):
        ap.error("Output folder must be empty to avoid duplicate messages")
    args.output.mkdir(parents=True, exist_ok=True)

    selected = set(args.user_id)
    counts: Counter[str] = Counter()
    names: dict[str, tuple[str, str]] = {}
    pool = FilePool(args.output, args.max_open)
    try:
        for msg in iter_messages(args.input):
            uid = msg["author_id"]
            if selected and uid not in selected:
                continue
            counts[uid] += 1
            names[uid] = (msg["display_name"], msg["username"])
            pool.write(uid, json.dumps(msg, ensure_ascii=False))
    finally:
        pool.close()

    with (args.output / "users.csv").open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("user_id", "display_name", "username", "messages", "file"))
        for uid, num in counts.most_common():
            display, username = names[uid]
            # Prefix spreadsheet formula-looking cells to avoid CSV formula injection.
            display = "'" + display if display and display[0] in "=+-@" else display
            username = "'" + username if username and username[0] in "=+-@" else username
            writer.writerow((uid, display, username, num, f"{uid}.jsonl"))
    print(f"Extracted {sum(counts.values()):,} messages from {len(counts):,} users into {args.output}")


if __name__ == "__main__":
    main()

