import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def load_notion_cli():
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    import notion_cli
    return notion_cli


nc = load_notion_cli()


class TestNotionCli(unittest.TestCase):
    def test_normalize_id_and_hex32(self):
        url = "https://www.notion.so/Project-Roadmap-v1-a1b2c3d4e5f64789a0b1c2d3e4f56789?pvs=4"
        uuid = "a1b2c3d4-e5f6-4789-a0b1-c2d3e4f56789"
        self.assertEqual(nc.hex32(url), "a1b2c3d4e5f64789a0b1c2d3e4f56789")
        self.assertEqual(nc.hex32(uuid), "a1b2c3d4e5f64789a0b1c2d3e4f56789")

    def test_md_to_rich_text_links_and_mentions(self):
        spans = nc.md_to_rich_text(
            "See [Index](notion://12345678-90ab-cdef-1234-567890abcdef), "
            "ping [@Alex](notion://user/11111111-2222-3333-4444-555555555555), "
            "and check `code` + **bold** + [GitHub](https://github.com)."
        )
        types = [s["type"] for s in spans]
        self.assertIn("mention", types)
        mentions = [s["mention"] for s in spans if s["type"] == "mention"]
        self.assertEqual(mentions[0]["type"], "page")
        self.assertEqual(mentions[0]["page"]["id"], "1234567890abcdef1234567890abcdef")
        self.assertEqual(mentions[1]["type"], "user")
        self.assertEqual(mentions[1]["user"]["id"], "11111111222233334444555555555555")

    def test_md_to_blocks_tables_callouts_and_todos(self):
        md = "\n".join(
            [
                "## Section",
                "> [!CALLOUT] ✅ Shipped cleanly",
                "- [x] Done item",
                "- [ ] Pending item",
                "| Col A | Col B |",
                "| --- | --- |",
                "| v1 | v2 |",
            ]
        )
        blocks = nc.md_to_blocks(md)
        self.assertEqual(
            [b["type"] for b in blocks],
            ["heading_2", "callout", "to_do", "to_do", "table"],
        )
        self.assertEqual(blocks[1]["callout"]["icon"]["emoji"], "✅")
        self.assertTrue(blocks[2]["to_do"]["checked"])
        self.assertFalse(blocks[3]["to_do"]["checked"])
        self.assertTrue(blocks[4]["table"]["has_column_header"])
        self.assertEqual(len(blocks[4]["table"]["children"]), 2)

    def test_comment_split_and_truncate(self):
        long_text = "\n".join(f"Line {i}: " + ("x" * 60) for i in range(40))
        parts, truncated = nc.split_or_truncate_comment(long_text, truncate=False)
        self.assertFalse(truncated)
        self.assertGreater(len(parts), 1)
        for idx, part in enumerate(parts, 1):
            self.assertLess(len(part), nc.COMMENT_CAP)
            self.assertTrue(part.startswith(f"[part {idx}/{len(parts)}]\n"))

        single, was_trunc = nc.split_or_truncate_comment(long_text, truncate=True)
        self.assertTrue(was_trunc)
        self.assertEqual(len(single), 1)
        self.assertLess(len(single[0]), nc.COMMENT_CAP)
        self.assertIn("[cut:", single[0])

    def test_token_resolution_env_and_dispatch_file(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / "notion.env"
            env_file.write_text('export NOTION_API_TOKEN="ntn_test_from_file"\n', encoding="utf-8")
            clean_env = {"SA_DISPATCH_NOTION_ENV": str(env_file)}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                tok, src = nc.resolve_token_with_source()
                self.assertEqual(tok, "ntn_test_from_file")
                self.assertEqual(src, "env-file:SA_DISPATCH_NOTION_ENV")

            with mock.patch.dict(os.environ, {"NOTION_TOKEN": "ntn_direct"}, clear=True):
                tok2, src2 = nc.resolve_token_with_source()
                self.assertEqual(tok2, "ntn_direct")
                self.assertEqual(src2, "env:NOTION_TOKEN")


if __name__ == "__main__":
    unittest.main()
