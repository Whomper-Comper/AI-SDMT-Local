"""Tests for SQLite WAL + FTS5 catalog ingestion, search, tagging, sets and bulk ops."""
import json
import tempfile
import unittest
from pathlib import Path

from discord_ai_trainer.storage import db


def write_sample_jsonl(folder: Path) -> Path:
    records = [
        {"id": "html-aaaa111122223333-000000000001", "channel_id": "chan-general", "author_id": "111111111111111111",
         "display_name": "Alice", "username": "alice", "timestamp": "2026-07-17T10:00:00+00:00",
         "text": "Anyone up for a ranked match tonight?", "attachments": []},
        {"id": "html-aaaa111122223333-000000000002", "channel_id": "chan-general", "author_id": "222222222222222222",
         "display_name": "Bob", "username": "bob", "timestamp": "2026-07-17T10:00:30+00:00",
         "reply_excerpt": "Anyone up for a ranked match tonight?", "reply_author": "Alice",
         "text": "Yes! Ping <@111111111111111111> when ready — check https://example.com", "attachments": [{"name": "pic.png", "location": "https://cdn/pic.png"}]},
        {"id": "html-aaaa111122223333-000000000003", "channel_id": "chan-general", "author_id": "333333333333333333",
         "display_name": "SpamBot", "username": "bot", "timestamp": "2026-07-17T10:01:00+00:00",
         "text": "Welcome to the server!", "attachments": []},
    ]
    out = folder / "sample.jsonl"
    out.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return out


class StorageTest(unittest.TestCase):
    def test_import_dedup_search_tags_collections_and_bulk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = write_sample_jsonl(root)
            conn = db.connect(root / "catalog.sqlite3")
            try:
                first = db.import_path(conn, src)
                self.assertEqual(first["messages_inserted"], 3)
                self.assertEqual(first["errors"], [])

                # Re-importing unchanged file skips it; forced re-import deduplicates by msg_id.
                skipped = db.import_path(conn, src)
                self.assertEqual(skipped["files_skipped"], 1)
                forced = db.import_path(conn, src, force=True)
                self.assertEqual(forced["messages_inserted"], 0)

                st = db.stats(conn)
                self.assertEqual(st["messages"], 3)
                self.assertEqual(st["channels"], 1)
                self.assertEqual(st["users"], 3)

                # FTS5 search indexes text + reply_excerpt (so Alice's post and Bob's reply quoting it both match)
                res = db.search_messages(conn, {"q": 'ranked "tonight"'})
                self.assertEqual(res["total"], 2)
                self.assertEqual(res["items"][0]["author_id"], "111111111111111111")
                # Searching Bob-only text matches solely Bob's row
                bob_only = db.search_messages(conn, {"q": "when ready"})
                self.assertEqual(bob_only["total"], 1)
                self.assertEqual(bob_only["items"][0]["author_id"], "222222222222222222")
                safe = db.search_messages(conn, {"q": "<@111111111111111111> -- !! ???"})
                self.assertGreaterEqual(safe["total"], 1)

                # Message details & scrubbed preview + resolved parent
                bob_rid = db.search_messages(conn, {"author_ids": ["222222222222222222"]})["items"][0]["rid"]
                detail = db.get_message(conn, bob_rid)
                self.assertIn("@member", detail["scrubbed_preview"])
                self.assertIn("[LINK]", detail["scrubbed_preview"])
                self.assertIsNotNone(detail["parent"])
                self.assertEqual(detail["parent"]["author_id"], "111111111111111111")

                ctx = db.message_context(conn, bob_rid, radius=5)
                self.assertEqual(len(ctx["items"]), 3)
                self.assertEqual(ctx["anchor"], bob_rid)

                # Tags, collections, exclusions & bulk actions
                tag_id = db.create_tag(conn, "high-quality")
                changed = db.bulk_messages(conn, "tag", rids=[bob_rid], value=tag_id)
                self.assertEqual(changed, 1)
                self.assertEqual(db.search_messages(conn, {"tag_id": tag_id})["total"], 1)

                db.bulk_messages(conn, "star", rids=[bob_rid])
                self.assertEqual(db.search_messages(conn, {"starred_only": True})["total"], 1)

                # Exclude spam bot user -> excluded='hide' drops bot's message.
                db.update_user(conn, "333333333333333333", excluded=True)
                self.assertEqual(db.search_messages(conn, {"excluded": "hide"})["total"], 2)
                self.assertEqual(db.search_messages(conn, {"excluded": "only"})["total"], 1)

                col_id = db.create_collection(conn, "curated")
                db.collection_item(conn, col_id, "channel", "chan-general", "include")
                db.collection_item(conn, col_id, "user", "333333333333333333", "exclude")
                cols = db.list_collections(conn)
                self.assertEqual(cols[0]["message_count"], 2)
                self.assertEqual(db.search_messages(conn, {"collection_id": col_id})["total"], 2)
            finally:
                conn.close()

    def test_multi_worker_parallel_folder_import(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "split_exports"
            folder.mkdir()
            for idx in range(6):
                part = folder / f"part_{idx}.jsonl"
                rows = [
                    {"id": f"m-{idx}-{n}", "channel_id": "ch-multi", "author_id": f"u{idx}",
                     "display_name": f"User{idx}", "timestamp": f"2026-08-01T10:{idx:02d}:{n:02d}+00:00",
                     "text": f"Parallel message {idx}-{n}"}
                    for n in range(10)
                ]
                part.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            conn = db.connect(root / "multi.sqlite3")
            try:
                res = db.import_path(conn, folder, workers=4)
                self.assertEqual(res["files_done"], 6)
                self.assertEqual(res["messages_inserted"], 60)
                self.assertEqual(res["errors"], [])
                self.assertEqual(db.stats(conn)["messages"], 60)
                self.assertEqual(db.search_messages(conn, {"q": "Parallel"})["total"], 60)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
