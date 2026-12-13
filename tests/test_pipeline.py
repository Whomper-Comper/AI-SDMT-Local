import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from discord_ai_trainer.pipeline.archive import read_messages, sniff_format
from discord_ai_trainer.pipeline.train import encode_pair

SAMPLE = """# general

Original conversation link: <https://discord.com/channels/100/200/300>

## Message 123456789012345678

By @Alice (alice#0 111111111111111111)
at *2025-01-01 10:00:00.000 UTC*

````txt
Hello Bob!
## Message 999999999999999999
This line is part of Alice's message.
````

## Message 123456789012345679

By @Bob (bob#0 222222222222222222)
at *2025-01-01 10:00:12.000 UTC*
in reply to [123456789012345678](#message-123456789012345678)

```txt
Hello Alice!
```

**Attachments:**

- [x.png](200/456_x.png)

## Message 123456789012345680

By @Alice (alice#0 111111111111111111)
at *2025-01-01 10:00:14.000 UTC*
**MODIFIED** last time at *2025-01-01 10:05:30.000 UTC*

```txt
How are you?
```
"""


def make_message(mid, uid, name, timestamp, text, reply=None, deleted=False):
    ref = ""
    if reply:
        ref = (f"\nin reply to {'**DELETED MESSAGE** (' + reply + ')' if deleted else '[' + reply + '](#message-' + reply + ')'}")
    return f"\n## Message {mid}\n\nBy @{name} ({name.lower()}#0 {uid})\nat *2025-01-01 10:00:{timestamp:02d}.000 UTC*{ref}\n\n```txt\n{text}\n```\n"


class PipelineTest(unittest.TestCase):
    def run_convert(self, archive, out, *options):
        return subprocess.run(
            [sys.executable, "-m", "discord_ai_trainer.pipeline.prepare_dataset",
             "--input", str(archive), "--output", str(out), "--validation-percent", "0", *options],
            capture_output=True, text=True)

    def test_markdown_parser_isolation_and_pairs(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            archive = root / "archive"
            archive.mkdir()
            file = archive / "200.md"
            file.write_text(SAMPLE, encoding="utf-8")
            messages = list(read_messages(file))
            self.assertEqual(len(messages), 3)
            self.assertEqual(messages[0]["fidelity"], "markdown")
            self.assertEqual(messages[0]["text"], "Hello Bob!\n## Message 999999999999999999\nThis line is part of Alice's message.")
            self.assertEqual(messages[1]["reply_to"], "123456789012345678")
            self.assertFalse(messages[1]["reply_deleted"])
            self.assertEqual(messages[1]["attachments"][0]["name"], "x.png")
            self.assertTrue(messages[2]["edited_at"].startswith("2025-01-01"))

            users = root / "users"
            subprocess.run(
                [sys.executable, "-m", "discord_ai_trainer.pipeline.isolate_users",
                 "--input", str(archive), "--output", str(users)],
                check=True, capture_output=True)
            self.assertEqual(len((users / "111111111111111111.jsonl").read_text(encoding="utf-8").splitlines()), 2)
            self.assertEqual(len((users / "222222222222222222.jsonl").read_text(encoding="utf-8").splitlines()), 1)
            self.assertEqual(
                json.loads((users / "222222222222222222.jsonl").read_text(encoding="utf-8").strip())["reply_to"],
                "123456789012345678")

            # Also verify reading back the isolated JSONL format directly.
            reloaded = list(read_messages(users / "222222222222222222.jsonl"))
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0]["text"], "Hello Alice!")

            data = root / "dataset"
            proc = self.run_convert(archive, data)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            rows = [json.loads(line) for line in (data / "train.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["pair_type"], "reply")
            self.assertEqual(rows[0]["completion"][0]["content"], "Hello Alice!")
            self.assertNotIn("111111111111111111", json.dumps(rows))
            self.assertFalse((data / "reply_index.sqlite3").exists())

    def test_embedded_json_html_and_converter_json(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            payload = {
                "schema_version": 1,
                "channel": {"id": "999", "name": "general"},
                "exported_at": "2026-10-28T12:00:00Z",
                "messages": [
                    {
                        "id": "1001", "channel_id": "999", "timestamp": "2026-10-28T12:00:00Z",
                        "author": {"id": "10", "username": "alice", "global_name": "Alice"},
                        "content": "Ready to play <script>test</script>?", "attachments": [],
                    },
                    {
                        "id": "1002", "channel_id": "999", "timestamp": "2026-10-28T12:00:20Z",
                        "author": {"id": "20", "username": "bob", "global_name": "Bob"},
                        "content": "Yes joining now!",
                        "message_reference": {"message_id": "1001", "channel_id": "999"},
                        "referenced_message": {"id": "1001", "author": {"id": "10", "global_name": "Alice"}, "content": "Ready to play?"},
                        "attachments": [{"filename": "map.png", "url": "https://cdn.example/map.png"}],
                    },
                ],
            }
            escaped = json.dumps(payload).replace("<", "\\u003c")
            html_file = root / "archive_general.html"
            html_file.write_text(
                f'<!doctype html><html><body><script type="application/json" id="discord-archive-data">{escaped}</script></body></html>',
                encoding="utf-8")
            self.assertEqual(sniff_format(html_file), "embedded_json")
            msgs = list(read_messages(html_file))
            self.assertEqual(len(msgs), 2)
            self.assertEqual(msgs[0]["fidelity"], "embedded_json")
            self.assertEqual(msgs[0]["channel_name"], "general")
            self.assertEqual(msgs[1]["reply_to"], "1001")
            self.assertEqual(msgs[1]["attachments"][0]["name"], "map.png")

            # Rust converter _full.json format
            conv_payload = {
                "schema_version": 1, "format": "full", "message_count": 1,
                "messages": [{
                    "id": "2001", "channel_id": "999",
                    "author": {"id": "10", "username": "alice", "display_name": "Alice", "avatar_url": None, "bot": False},
                    "timestamp": "2026-10-28T13:00:00Z", "timestamp_display": None, "edited_timestamp": None,
                    "content": "From Rust converter", "reply": {"message_id": "1002", "author": {"display_name": "Bob"}, "content": "Yes joining now!", "unavailable": False, "truncated": False},
                    "attachments": [], "source": {"file": "archive.html", "index": 1, "fidelity": "embedded_json"},
                }],
            }
            conv_file = root / "export_full.json"
            conv_file.write_text(json.dumps(conv_payload), encoding="utf-8")
            self.assertEqual(sniff_format(conv_file), "converter_json")
            cmsgs = list(read_messages(conv_file))
            self.assertEqual(len(cmsgs), 1)
            self.assertEqual(cmsgs[0]["id"], "2001")
            self.assertEqual(cmsgs[0]["reply_to"], "1002")
            self.assertEqual(cmsgs[0]["fidelity"], "converter_json")

    def test_v21_compact_json_normalized_jsonl_and_gzip(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            compact_doc = {
                "schema_version": 1,
                "format": "compact",
                "channel": {"id": "777", "name": "dev-chat"},
                "messages": [
                    {"i": "5001", "a": ["10", "Alice", "alice"], "t": "2026-10-28T12:00:00Z", "c": "Hello compact!"},
                    {"i": "5002", "a": ["20", "Bob", "bob"], "t": "2026-10-28T12:01:00Z", "c": "Replying back",
                     "r": {"i": "5001", "h": "777", "a": ["10", "Alice"], "c": "Hello compact!"},
                     "m": {"a": [{"filename": "shot.png", "url": "https://cdn.example/shot.png"}]}},
                ],
                "message_count": 2,
            }
            gz_compact = root / "export_compact.json.gz"
            with gzip.open(gz_compact, "wt", encoding="utf-8") as fh:
                json.dump(compact_doc, fh)
            self.assertEqual(sniff_format(gz_compact), "compact_json")
            msgs = list(read_messages(gz_compact))
            self.assertEqual(len(msgs), 2)
            self.assertEqual(msgs[0]["channel_id"], "777")
            self.assertEqual(msgs[0]["channel_name"], "dev-chat")
            self.assertEqual(msgs[1]["reply_to"], "5001")
            self.assertEqual(msgs[1]["reply_author"], "Alice")
            self.assertEqual(msgs[1]["attachments"][0]["name"], "shot.png")
            self.assertEqual(msgs[1]["fidelity"], "compact_json")

            # v2.1 normalized JSONL inside .jsonl.gz
            norm_lines = [
                {"id": "6001", "channel_id": "888", "author": {"id": "10", "display_name": "Alice", "username": "alice"},
                 "timestamp": "2026-10-29T09:00:00Z", "content": "Normalized line 1", "attachments": []},
                {"id": "6002", "channel_id": "888", "author": {"id": "20", "display_name": "Bob", "username": "bob"},
                 "timestamp": "2026-10-29T09:00:10Z", "content": "Normalized line 2",
                 "reply": {"message_id": "6001", "author": {"display_name": "Alice"}, "content": "Normalized line 1"},
                 "attachments": []},
            ]
            gz_jsonl = root / "stream.jsonl.gz"
            with gzip.open(gz_jsonl, "wt", encoding="utf-8") as fh:
                for row in norm_lines:
                    fh.write(json.dumps(row) + "\n")
            jmsgs = list(read_messages(gz_jsonl))
            self.assertEqual(len(jmsgs), 2)
            self.assertEqual(jmsgs[0]["fidelity"], "normalized_jsonl")
            self.assertEqual(jmsgs[1]["reply_to"], "6001")

    def test_distant_reply_deletion_does_not_pair_with_random_previous(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            a, b = "111111111111111111", "222222222222222222"
            parent, unrelated, reply, dead, missing, last = [str(123456789012345670 + i) for i in range(6)]
            source = root / "100.md"
            source.write_text("# general\n" +
                make_message(parent, a, "Alice", 0, "Parent question") +
                make_message(unrelated, b, "Bob", 1, "Unrelated message") +
                make_message(reply, b, "Bob", 2, "Reply to parent", reply=parent) +
                make_message(dead, a, "Alice", 3, "Parent was deleted", reply="999999999999999999", deleted=True) +
                make_message(missing, a, "Alice", 4, "No stored parent", reply="888888888888888888") +
                make_message(last, b, "Bob", 5, "Plain nearby reply"),
                encoding="utf-8")
            self.assertTrue(list(read_messages(source))[3]["reply_deleted"])
            out = root / "pairs"
            result = self.run_convert(source, out)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            rows = [json.loads(s) for s in (out / "train.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual([r["pair_type"] for r in rows], ["adjacent", "reply", "adjacent"])
            self.assertIn("Parent question", rows[1]["prompt"][1]["content"])
            self.assertNotIn("Unrelated message", rows[1]["prompt"][1]["content"])
            self.assertNotIn("Parent was deleted", " ".join(r["completion"][0]["content"] for r in rows))
            self.assertNotIn("No stored parent", " ".join(r["completion"][0]["content"] for r in rows))
            only = root / "only"
            proc = self.run_convert(source, only, "--mode", "reply")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertEqual(len((only / "train.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_allowlist_filters_other_users(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            a = root / "a.md"
            a.write_text(SAMPLE, encoding="utf-8")
            allowed = root / "allowed.txt"
            allowed.write_text("111111111111111111\n", encoding="utf-8")
            proc = self.run_convert(a, root / "data", "--allow-users-file", str(allowed))
            self.assertNotEqual(proc.returncode, 0)

    def test_loss_is_only_on_completion_and_length_is_bounded(self):
        class DummyTokenizer:
            def apply_chat_template(self, messages, tokenize, add_generation_prompt=False):
                txt = "|".join(f"{m['role']}:{m['content']}" for m in messages)
                if add_generation_prompt:
                    txt += "|assistant:"
                return list(txt.encode())

        class PrefixTokenizer(DummyTokenizer):
            def apply_chat_template(self, messages, tokenize, add_generation_prompt=False):
                if messages[-1]["role"] == "assistant":
                    prefix = super().apply_chat_template(messages[:-1], tokenize, True)
                    return prefix + list(messages[-1]["content"].encode()) + [99]
                return super().apply_chat_template(messages, tokenize, add_generation_prompt)

        row = {"prompt": [{"role": "system", "content": "instruction"},
                          {"role": "user", "content": "Some context " * 80}],
               "completion": [{"role": "assistant", "content": "Yes!"}]}
        enc = encode_pair(PrefixTokenizer(), row, 96)
        self.assertIsNotNone(enc)
        self.assertLessEqual(len(enc["input_ids"]), 96)
        self.assertEqual(enc["labels"][-5:], list(b"Yes!") + [99])
        self.assertTrue(all(x == -100 for x in enc["labels"][:-5]))


if __name__ == "__main__":
    unittest.main()
