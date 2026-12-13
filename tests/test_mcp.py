"""Tests for the Antigravity MCP server tools and real stdio JSON-RPC handshake."""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from discord_ai_trainer.mcp_server import server


class McpServerTest(unittest.TestCase):
    def test_mcp_tools_end_to_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "data" / "raw"
            raw.mkdir(parents=True)
            archive = raw / "chat.jsonl"
            archive.write_text("\n".join(json.dumps(r) for r in [
                {"id": "101", "channel_id": "ch-mcp", "author_id": "a1", "display_name": "Alpha",
                 "timestamp": "2026-10-01T12:00:00+00:00", "text": "Testing MCP archiver tool"},
                {"id": "102", "channel_id": "ch-mcp", "author_id": "a2", "display_name": "Beta",
                 "timestamp": "2026-10-01T12:00:10+00:00", "reply_to": "101", "text": "Confirmed working smoothly"},
            ]) + "\n", encoding="utf-8")

            old_root, old_data, old_db = server.ROOT, server.DATA, server.DB_PATH
            server.ROOT, server.DATA, server.DB_PATH = root, root / "data", root / "data" / "catalog.sqlite3"
            try:
                inspected = server.archiver_inspect_archive(str(archive))
                self.assertEqual(inspected["messages"], 2)
                self.assertTrue(inspected["exact_ids"])

                converted = server.archiver_convert_to_jsonl(str(archive), str(root / "converted.jsonl"))
                self.assertEqual(converted["messages"], 2)

                imp = server.catalog_import(str(archive))
                self.assertEqual(imp["messages_inserted"], 2)
                self.assertEqual(server.catalog_stats()["messages"], 2)
                self.assertEqual(len(server.list_chats()), 1)
                self.assertEqual(len(server.list_users("Alpha")), 1)

                found = server.search_messages(query="smoothly")
                self.assertEqual(found["total"], 1)
                rid = found["items"][0]["rid"]
                self.assertEqual(len(server.get_message_context(rid)["items"]), 2)

                created = server.create_training_set("mcp-set", channel_ids=["ch-mcp"])
                self.assertEqual(len(server.list_training_sets()), 1)

                exp = server.export_for_colab(
                    name="mcp_colab_test", collection_id=created["collection_id"], mode="reply",
                    transfer_mode="upload", gpu_preset="colab_t4")
                self.assertEqual(exp["stats"]["train"], 1)
                self.assertTrue(Path(exp["notebook"]).is_file())
                self.assertEqual(len(server.list_exports()), 1)

                self.assertEqual(server.set_exclusion("chat", "ch-mcp", True)["ok"], True)
                self.assertFalse(server.gui_status(port=19876)["running"])
            finally:
                server.ROOT, server.DATA, server.DB_PATH = old_root, old_data, old_db

    def test_stdio_protocol_handshake(self):
        async def run_handshake():
            env = dict(os.environ, PYTHONUTF8="1")
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "discord_ai_trainer.mcp_server.server"],
                env=env,
            )
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    names = {t.name for t in tools.tools}
                    self.assertIn("archiver_info", names)
                    self.assertIn("gui_start", names)
                    self.assertIn("export_for_colab", names)
                    res = await session.call_tool("archiver_info", {})
                    self.assertFalse(res.isError)
                    payload = json.loads(res.content[0].text)
                    self.assertTrue(payload["wasm_engine_present"])
                    self.assertTrue(payload["vencord_companion_present"])

        asyncio.run(run_handshake())


if __name__ == "__main__":
    unittest.main()
