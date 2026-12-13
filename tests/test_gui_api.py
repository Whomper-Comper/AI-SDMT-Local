"""End-to-end FastAPI GUI tests + strict pure-black square CSS design-contract test."""
import gzip
import json
import re
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from discord_ai_trainer.gui.app import STATIC, create_app


def wait_job(client: TestClient, job_id: str) -> dict:
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError(f"Job {job_id} did not finish")


class GuiApiAndDesignTest(unittest.TestCase):
    def test_pure_black_square_zero_blue_glow_css_contract(self):
        css = (STATIC / "styles.css").read_text(encoding="utf-8")
        # Strip comments
        css_clean = re.sub(r"/\*[\s\S]*?\*/", "", css)

        # 1. Global zero radius & zero glow
        self.assertIn("border-radius: 0 !important", css_clean)
        self.assertIn("box-shadow: none !important", css_clean)
        # No non-zero border-radius anywhere
        for m in re.finditer(r"border-radius\s*:\s*([^;]+);", css_clean, re.I):
            val = m.group(1).replace("!important", "").strip()
            self.assertIn(val, ("0", "0px"), f"Non-zero border-radius found: {m.group(0)}")
        # No non-none box-shadow anywhere
        for m in re.finditer(r"box-shadow\s*:\s*([^;]+);", css_clean, re.I):
            val = m.group(1).replace("!important", "").strip()
            self.assertEqual(val, "none", f"Glowing box-shadow found: {m.group(0)}")

        # 2. Pure black primary background & zero blue/indigo/blurple colors
        self.assertRegex(css_clean, r"--bg\s*:\s*#000000\s*;")
        for m in re.finditer(r"#([0-9a-fA-F]{6})\b", css_clean):
            hx = m.group(1).lower()
            r, g, b = int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16)
            is_gray = (r == g == b)
            is_danger_red = (hx == "e5484d")
            self.assertTrue(is_gray or is_danger_red, f"Unexpected non-monochrome/blue color #{hx} in styles.css")
            self.assertFalse(b > r + 15 and b > g + 10, f"Blue hue detected: #{hx}")

        # 3. No .innerHTML assignment in app.js code (XSS safety)
        js = (STATIC / "app.js").read_text(encoding="utf-8")
        js_clean = re.sub(r"/\*[\s\S]*?\*/|//[^\n]*", "", js)
        self.assertNotRegex(js_clean, r"\.innerHTML\b")

    def test_full_api_workflow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "data" / "raw").mkdir(parents=True)
            sample = root / "data" / "raw" / "test_chat.jsonl"
            sample.write_text("\n".join(json.dumps(r) for r in [
                {"id": "m1", "channel_id": "ch-alpha", "author_id": "u1", "display_name": "Alice",
                 "timestamp": "2026-09-01T10:00:00+00:00", "text": "Hello everyone in alpha"},
                {"id": "m2", "channel_id": "ch-alpha", "author_id": "u2", "display_name": "Bob",
                 "timestamp": "2026-09-01T10:00:15+00:00", "reply_to": "m1", "text": "Hey Alice! Ready to train?"},
            ]) + "\n", encoding="utf-8")

            app = create_app(root)
            client = TestClient(app, base_url="http://127.0.0.1:8765")

            # Health & static assets
            self.assertEqual(client.get("/api/health").json()["ok"], True)
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/static/styles.css").status_code, 200)

            # Non-loopback host rejected
            bad = TestClient(app, base_url="http://evil.example:8765")
            self.assertEqual(bad.get("/api/health").status_code, 403)

            # Import via path job
            job_id = client.post("/api/import/path", json={"path": str(root / "data" / "raw")}).json()["job_id"]
            job = wait_job(client, job_id)
            self.assertEqual(job["status"], "done")
            self.assertEqual(job["result"]["messages_inserted"], 2)

            # Stats, channels, users, FTS search
            self.assertEqual(client.get("/api/stats").json()["messages"], 2)
            self.assertEqual(len(client.get("/api/channels").json()), 1)
            self.assertEqual(client.get("/api/users").json()["total"], 2)
            msgs = client.get("/api/messages", params={"q": "train"}).json()
            self.assertEqual(msgs["total"], 1)
            rid = msgs["items"][0]["rid"]

            # Inspector & context
            detail = client.get(f"/api/messages/{rid}").json()
            self.assertEqual(detail["parent"]["msg_id"], "m1")
            self.assertEqual(len(client.get(f"/api/messages/{rid}/context").json()["items"]), 2)

            # Tags, collections & bulk ops
            tag_id = client.post("/api/tags", json={"name": "gold"}).json()["id"]
            self.assertEqual(client.post("/api/messages/bulk", json={"action": "tag", "rids": [rid], "value": tag_id}).json()["changed"], 1)
            col_id = client.post("/api/collections", json={"name": "alpha-set"}).json()["id"]
            self.assertEqual(client.post(f"/api/collections/{col_id}/items", json={"item_type": "channel", "item_id": "ch-alpha"}).status_code, 200)

            # Upload endpoint (supports .jsonl.gz streaming too!)
            gz_bytes = gzip.compress((json.dumps({
                "id": "m3", "channel_id": "ch-alpha", "author_id": "u1", "display_name": "Alice",
                "timestamp": "2026-09-01T10:00:30+00:00", "reply_to": "m2", "text": "Yes lets run Colab!"
            }) + "\n").encode("utf-8"))
            up = client.post("/api/import/upload", files=[
                ("files", ("extra.jsonl.gz", gz_bytes, "application/gzip"))
            ])
            self.assertEqual(up.status_code, 200)
            self.assertEqual(wait_job(client, up.json()["job_id"])["status"], "done")

            # Colab export + download notebook & zip
            exp_job_id = client.post("/api/colab/export", json={
                "name": "api_run", "collection_id": col_id, "mode": "reply", "validation_percent": 0, "transfer_mode": "upload"
            }).json()["job_id"]
            exp_job = wait_job(client, exp_job_id)
            self.assertEqual(exp_job["status"], "done", exp_job.get("error"))
            self.assertEqual(exp_job["result"]["stats"]["train"], 2)

            exports = client.get("/api/colab/exports").json()
            self.assertEqual(len(exports), 1)
            eid = exports[0]["id"]
            nb_res = client.get(f"/api/colab/exports/{eid}/download/notebook")
            self.assertEqual(nb_res.status_code, 200)
            self.assertEqual(json.loads(nb_res.text)["nbformat"], 4)
            zip_res = client.get(f"/api/colab/exports/{eid}/download/zip")
            self.assertEqual(zip_res.status_code, 200)


if __name__ == "__main__":
    unittest.main()
