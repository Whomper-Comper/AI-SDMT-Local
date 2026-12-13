"""Tests for Colab dataset bundle generation, nbformat v4 validity, AST check and Drive copy."""
import ast
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from discord_ai_trainer.colab import exporter
from discord_ai_trainer.storage import db


def seed_catalog(root: Path):
    conn = db.connect(root / "catalog.sqlite3")
    rows = [
        {"id": "10001", "channel_id": "ch1", "author_id": "u1", "display_name": "Alice",
         "timestamp": "2026-08-01T12:00:00+00:00", "text": "Are we playing tonight?"},
        {"id": "10002", "channel_id": "ch1", "author_id": "u2", "display_name": "Bob",
         "timestamp": "2026-08-01T12:00:20+00:00", "reply_to": "10001", "text": "Yeah give me five minutes"},
        {"id": "10003", "channel_id": "ch1", "author_id": "u1", "display_name": "Alice",
         "timestamp": "2026-08-01T12:00:40+00:00", "reply_to": "10002", "text": "Cool I will open the lobby"},
        {"id": "10004", "channel_id": "ch1", "author_id": "u3", "display_name": "Bot",
         "timestamp": "2026-08-01T12:01:00+00:00", "text": "Automated system alert"},
    ]
    src = root / "chat.jsonl"
    src.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    db.import_path(conn, src)
    db.update_user(conn, "u3", excluded=True)
    return conn


class ColabExportTest(unittest.TestCase):
    def test_export_notebook_ast_zip_and_drive_sync(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            conn = seed_catalog(root)
            try:
                drive = root / "fake_drive"
                out = exporter.export_for_colab(
                    conn,
                    {
                        "name": "My Chat / Run!",
                        "channel_ids": ["ch1"],
                        "mode": "reply",
                        "validation_percent": 0,
                        "gpu_preset": "colab_t4",
                        "transfer_mode": "drive",
                        "drive_dir": str(drive),
                    },
                    root / "exports",
                )
                self.assertEqual(out["run"], "My_Chat_Run")
                self.assertEqual(out["stats"]["train"], 2)
                self.assertEqual(out["stats"]["reply_pairs"], 2)

                nb_path = Path(out["notebook"])
                nb = json.loads(nb_path.read_text(encoding="utf-8"))
                self.assertEqual(nb["nbformat"], 4)
                self.assertEqual(nb["nbformat_minor"], 5)
                code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
                self.assertGreaterEqual(len(code_cells), 6)
                for idx, cell in enumerate(code_cells):
                    source = "".join(cell["source"])
                    ast.parse(source, filename=f"cell_{idx}.py")
                    self.assertNotIn("__RUN__", source)
                    self.assertNotIn("__MODEL_ID__", source)

                # Zip integrity
                with zipfile.ZipFile(out["zip"]) as zf:
                    names = set(zf.namelist())
                    self.assertEqual(names, {"train.jsonl", "validation.jsonl", "manifest.json"})
                    train_lines = zf.read("train.jsonl").decode("utf-8").splitlines()
                    self.assertEqual(len(train_lines), 2)
                    # Excluded bot must not appear
                    self.assertNotIn("Automated system alert", "\n".join(train_lines))

                # Drive sync copy
                drive_run = drive / "My_Chat_Run"
                self.assertTrue((drive_run / nb_path.name).is_file())
                self.assertTrue((drive_run / "train.jsonl").is_file())

                # Second export with same name suffixes cleanly (_2)
                out2 = exporter.export_for_colab(
                    conn, {"name": "My Chat / Run!", "mode": "reply", "validation_percent": 0}, root / "exports"
                )
                self.assertEqual(out2["run"], "My_Chat_Run_2")
                self.assertEqual(len(db.list_exports(conn)), 2)

                # Empty selection fails cleanly
                with self.assertRaises(ValueError):
                    exporter.export_for_colab(
                        conn, {"name": "empty", "starred_only": True, "validation_percent": 0}, root / "exports"
                    )
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
