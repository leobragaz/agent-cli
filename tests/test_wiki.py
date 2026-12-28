import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock


def load_notion_cli():
    script_path = Path(__file__).resolve().parents[1] / "bin" / "notion-cli"
    loader = importlib.machinery.SourceFileLoader("notion_cli", str(script_path))
    spec = importlib.util.spec_from_loader("notion_cli", loader)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


nc = load_notion_cli()


def rt(text, *, link=None, mention_page=None, mention_user=None, bold=False, code=False):
    if mention_page:
        return {
            "type": "mention",
            "plain_text": text,
            "mention": {"type": "page", "page": {"id": mention_page}},
        }
    if mention_user:
        return {
            "type": "mention",
            "plain_text": text,
            "mention": {"type": "user", "user": {"id": mention_user}},
        }
    obj = {"content": text}
    if link:
        obj["link"] = {"url": link}
    item = {"type": "text", "plain_text": text, "text": obj}
    if link:
        item["href"] = link
    if bold or code:
        item["annotations"] = {"bold": bold, "code": code}
    return item


def make_block(
    bid,
    btype,
    text="",
    *,
    rich_text=None,
    children=None,
    extra=None,
    last_edited_time="2026-12-20T10:00:00.000Z",
    last_edited_by="11111111111111111111111111111199",
):
    body = {}
    if btype == "divider":
        pass
    elif btype == "code":
        body = {"language": "plain text", "rich_text": rich_text if rich_text is not None else [rt(text)]}
    elif btype == "callout":
        body = {
            "icon": {"type": "emoji", "emoji": "💡"},
            "rich_text": rich_text if rich_text is not None else [rt(text)],
        }
    elif btype == "to_do":
        body = {"rich_text": rich_text if rich_text is not None else [rt(text)], "checked": False}
    elif btype == "child_page":
        body = {"title": text}
    elif btype == "child_database":
        body = {"title": text}
    elif btype == "table":
        body = {"table_width": 2, "has_column_header": True, "has_row_header": False}
    elif btype == "table_row":
        body = {"cells": []}
    else:
        body = {"rich_text": rich_text if rich_text is not None else [rt(text)]}
    if extra:
        body.update(extra)
    blk = {
        "object": "block",
        "id": bid,
        "type": btype,
        "has_children": bool(children),
        "archived": False,
        "last_edited_time": last_edited_time,
        "last_edited_by": {"object": "user", "id": last_edited_by},
        btype: body,
    }
    return blk


class FakeNotion:
    """Offline Notion API simulator for testing notion-cli wiki commands."""

    def __init__(self):
        self.pages = {}
        self.children = {}  # parent_id_hex -> list[block]
        self.blocks = {}  # block_id_hex -> block
        self.calls = []  # list[(method, path, body)]
        self.fail_rules = {}  # (method, path_substr) -> list[exception or status]
        self._seq = 1000
        self.read_back_corrupt = False

    def next_id(self):
        self._seq += 1
        return f"9999999999999999999999999999{self._seq:04d}"

    def add_page(
        self,
        pid,
        title,
        *,
        parent_id=None,
        blocks=None,
        last_edited_time="2026-12-20T10:00:00.000Z",
        archived=False,
    ):
        hid = nc.hex32(pid)
        parent = {"type": "page_id", "page_id": nc.hex32(parent_id)} if parent_id else {"type": "workspace", "workspace": True}
        self.pages[hid] = {
            "object": "page",
            "id": hid,
            "url": f"https://www.notion.so/{hid}",
            "archived": archived,
            "in_trash": archived,
            "last_edited_time": last_edited_time,
            "parent": parent,
            "properties": {"title": {"type": "title", "title": [rt(title)]}},
        }
        self.children[hid] = []
        if blocks:
            for b in blocks:
                self._register_block(hid, b)
        return hid

    def _register_block(self, parent_hid, blk, *, pos=None, after=None):
        b = json.loads(json.dumps(blk))
        if not b.get("id"):
            b["id"] = self.next_id()
        bhid = nc.hex32(b["id"])
        b["id"] = bhid
        b.setdefault("object", "block")
        b.setdefault("archived", False)
        b.setdefault("last_edited_time", "2026-12-20T10:00:00.000Z")
        b.setdefault("last_edited_by", {"object": "user", "id": "11111111111111111111111111111199"})
        btype = b["type"]
        # Normalize plain_text in rich_text / cells
        if isinstance(b.get(btype), dict):
            if "rich_text" in b[btype]:
                for span in b[btype]["rich_text"]:
                    if "plain_text" not in span:
                        if span.get("type") == "text":
                            span["plain_text"] = (span.get("text") or {}).get("content", "")
                        elif span.get("type") == "mention":
                            span["plain_text"] = span.get("plain_text", "link")
                    if span.get("type") == "text" and (span.get("text") or {}).get("link"):
                        span.setdefault("href", span["text"]["link"]["url"])
            if "cells" in b[btype]:
                for cell in b[btype]["cells"]:
                    for span in cell:
                        if "plain_text" not in span and span.get("type") == "text":
                            span["plain_text"] = (span.get("text") or {}).get("content", "")
            nested = b[btype].pop("children", None)
        else:
            nested = None
        if nested:
            b["has_children"] = True
            self.children[bhid] = []
            for child in nested:
                self._register_block(bhid, child)
        else:
            b.setdefault("has_children", bhid in self.children and bool(self.children[bhid]))
            self.children.setdefault(bhid, [])

        self.blocks[bhid] = b
        lst = self.children.setdefault(parent_hid, [])
        if pos == "start":
            lst.insert(0, b)
        elif after:
            ahid = nc.hex32(after)
            idx = next((i for i, x in enumerate(lst) if nc.hex32(x["id"]) == ahid), None)
            if idx is None:
                lst.append(b)
            else:
                lst.insert(idx + 1, b)
        else:
            lst.append(b)
        return b

    def add_table(self, parent_hid, tid, rows):
        table_blk = make_block(tid, "table", extra={"table_width": len(rows[0]), "has_column_header": True})
        row_blks = []
        for idx, r in enumerate(rows):
            cells = []
            for cell in r:
                if isinstance(cell, list):
                    cells.append(cell)
                else:
                    cells.append([rt(str(cell))])
            row_blks.append(make_block(f"{tid[:28]}{idx:04d}", "table_row", extra={"cells": cells}))
        table_blk["table"]["children"] = row_blks
        self._register_block(parent_hid, table_blk)
        return nc.hex32(tid)

    def request(self, method, path, body=None, *, version=None, retries=3, raise_on_error=False):
        self.calls.append((method, path, body))
        for (fm, fsub), queue in list(self.fail_rules.items()):
            if fm == method and fsub in path and queue:
                err = queue.pop(0)
                if isinstance(err, Exception):
                    if raise_on_error:
                        raise err
                    raise SystemExit(1)
                if raise_on_error:
                    raise nc.NotionAPIError(err, method, path, f"simulated error {err}")
                raise SystemExit(1)

        clean_path, _, qs = path.partition("?")
        params = {}
        if qs:
            for part in qs.split("&"):
                if "=" in part:
                    k, v = part.split("=", 1)
                    params[k] = v

        if method == "GET" and clean_path.startswith("/pages/"):
            pid = nc.hex32(clean_path[len("/pages/"):])
            if pid not in self.pages:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Page not found")
                raise SystemExit(1)
            return json.loads(json.dumps(self.pages[pid]))

        if method == "PATCH" and clean_path.startswith("/pages/"):
            pid = nc.hex32(clean_path[len("/pages/"):])
            if pid not in self.pages:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Page not found")
                raise SystemExit(1)
            if body and "archived" in body:
                self.pages[pid]["archived"] = bool(body["archived"])
                self.pages[pid]["in_trash"] = bool(body["archived"])
            if body and "properties" in body:
                self.pages[pid]["properties"].update(body["properties"])
            return json.loads(json.dumps(self.pages[pid]))

        if method == "POST" and clean_path == "/pages":
            parent_id = nc.hex32((body.get("parent") or {}).get("page_id", ""))
            title_spans = ((body.get("properties") or {}).get("title") or {}).get("title", [])
            title = "".join(
                (s.get("text") or {}).get("content", s.get("plain_text", "")) for s in title_spans
            )
            nid = self.next_id()
            self.add_page(nid, title, parent_id=parent_id)
            if parent_id in self.pages:
                self._register_block(parent_id, make_block(nid, "child_page", title))
            for ch in body.get("children", []):
                self._register_block(nid, ch)
            return json.loads(json.dumps(self.pages[nid]))

        if method == "GET" and re.match(r"^/blocks/[^/]+/children$", clean_path):
            bid = nc.hex32(clean_path.split("/")[2])
            if bid not in self.children and bid not in self.pages and bid not in self.blocks:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Block not found")
                raise SystemExit(1)
            all_items = [b for b in self.children.get(bid, []) if not b.get("archived")]
            page_size = int(params.get("page_size", "100"))
            start = int(params.get("start_cursor", "0")) if params.get("start_cursor") else 0
            chunk = all_items[start : start + page_size]
            has_more = (start + page_size) < len(all_items)
            return {
                "object": "list",
                "results": json.loads(json.dumps(chunk)),
                "has_more": has_more,
                "next_cursor": str(start + page_size) if has_more else None,
            }

        if method == "PATCH" and re.match(r"^/blocks/[^/]+/children$", clean_path):
            bid = nc.hex32(clean_path.split("/")[2])
            if bid not in self.children:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Block not found")
                raise SystemExit(1)
            pos = (body.get("position") or {}).get("type")
            after = body.get("after")
            added = []
            cur_after = after
            for idx, ch in enumerate(body.get("children", [])):
                if pos == "start" and idx == 0:
                    b = self._register_block(bid, ch, pos="start")
                    cur_after = b["id"]
                elif cur_after:
                    b = self._register_block(bid, ch, after=cur_after)
                    cur_after = b["id"]
                else:
                    b = self._register_block(bid, ch)
                if self.read_back_corrupt:
                    # Simulate write disappearing before read-back
                    self.children[bid].remove(b)
                added.append(b)
            return {"object": "list", "results": json.loads(json.dumps(added))}

        if method == "GET" and clean_path.startswith("/blocks/"):
            bid = nc.hex32(clean_path[len("/blocks/"):])
            if bid not in self.blocks:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Block not found")
                raise SystemExit(1)
            return json.loads(json.dumps(self.blocks[bid]))

        if method == "PATCH" and clean_path.startswith("/blocks/"):
            bid = nc.hex32(clean_path[len("/blocks/"):])
            if bid not in self.blocks:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Block not found")
                raise SystemExit(1)
            blk = self.blocks[bid]
            btype = blk["type"]
            if btype in body:
                for k, v in body[btype].items():
                    if k == "rich_text":
                        for span in v:
                            if "plain_text" not in span and span.get("type") == "text":
                                span["plain_text"] = (span.get("text") or {}).get("content", "")
                    blk[btype][k] = v
            return json.loads(json.dumps(blk))

        if method == "DELETE" and clean_path.startswith("/blocks/"):
            bid = nc.hex32(clean_path[len("/blocks/"):])
            if bid not in self.blocks:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Block not found")
                raise SystemExit(1)
            self.blocks[bid]["archived"] = True
            return json.loads(json.dumps(self.blocks[bid]))

        if method == "POST" and clean_path == "/search":
            res = [p for p in self.pages.values() if not p.get("archived")]
            return {"object": "list", "results": json.loads(json.dumps(res)), "has_more": False}

        raise AssertionError(f"Unhandled FakeNotion request: {method} {path}")


def run_cli(fake: FakeNotion, argv: list[str], *, env: dict | None = None, stdin_text: str | None = None):
    out = io.StringIO()
    err = io.StringIO()
    code = 0
    patch_env = env or {}
    with mock.patch.object(nc, "api_request", side_effect=fake.request):
        with mock.patch.dict(os.environ, patch_env, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                old_stdin = None
                if stdin_text is not None:
                    import sys
                    old_stdin = sys.stdin
                    sys.stdin = io.StringIO(stdin_text)
                try:
                    parser = nc.build_parser()
                    args = parser.parse_args(argv)
                    args.func(args)
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else 1
                finally:
                    if old_stdin is not None:
                        import sys
                        sys.stdin = old_stdin
    return code, out.getvalue(), err.getvalue()


def build_sample_workspace():
    """Creates a clean synthetic workspace with invented names & IDs."""
    fake = FakeNotion()
    root_id = fake.add_page("00000000000000000000000000000001", "Workspace Root")
    home_id = fake.add_page("10000000000000000000000000000001", "Wiki Home", parent_id=root_id)
    reg_id = fake.add_page("10000000000000000000000000000002", "Index", parent_id=home_id, blocks=[
        make_block("10000000000000000000000000000010", "heading_1", "Registry"),
    ])

    # Wiki 1: Alpha Wiki (standard page wiki)
    a_land = fake.add_page("20000000000000000000000000000001", "Alpha Wiki", parent_id=home_id)
    a_idx = fake.add_page("20000000000000000000000000000002", "Index", parent_id=a_land)
    a_log = fake.add_page("20000000000000000000000000000003", "Log", parent_id=a_land)
    a_sch = fake.add_page("20000000000000000000000000000004", "Schema", parent_id=a_land, blocks=[
        make_block("20000000000000000000000000000040", "heading_1", "Overview"),
        make_block("20000000000000000000000000000041", "paragraph", "LONG_SCHEMA_BODY_SHOULD_NOT_APPEAR_IN_ORIENT"),
        make_block("20000000000000000000000000000042", "heading_2", "Local conventions"),
        make_block("20000000000000000000000000000043", "code", "wiki-rules: 1\nlog_order: newest-first\n"),
        make_block("20000000000000000000000000000044", "paragraph", "Route API questions to Components."),
        make_block("20000000000000000000000000000045", "heading_2", "Other Notes"),
        make_block("20000000000000000000000000000046", "paragraph", "TRAILING_SCHEMA_TEXT_SHOULD_NOT_APPEAR"),
    ])
    a_doc = fake.add_page("20000000000000000000000000000005", "Widget API", parent_id=a_land, blocks=[
        make_block("20000000000000000000000000000050", "paragraph", "Handles widget requests."),
    ])
    fake._register_block(a_land, make_block(a_idx, "child_page", "Index"))
    fake._register_block(a_land, make_block(a_log, "child_page", "Log"))
    fake._register_block(a_land, make_block(a_sch, "child_page", "Schema"))
    fake._register_block(a_land, make_block(a_doc, "child_page", "Widget API"))
    long_summary = " — " + ("detail " * 40)
    fake._register_block(a_idx, make_block(
        "20000000000000000000000000000020",
        "bulleted_list_item",
        rich_text=[rt("Widget API", mention_page=a_doc), rt(long_summary)],
    ))

    # Wiki 2: alpha Wiki (differs only in case!)
    al_land = fake.add_page("30000000000000000000000000000001", "alpha Wiki", parent_id=home_id)
    al_idx = fake.add_page("30000000000000000000000000000002", "Index", parent_id=al_land)
    al_log = fake.add_page("30000000000000000000000000000003", "Log", parent_id=al_land)
    fake._register_block(al_land, make_block(al_idx, "child_page", "Index"))
    fake._register_block(al_land, make_block(al_log, "child_page", "Log"))

    # Wiki 3: Legacy Fleet (retired log!)
    r_land = fake.add_page("40000000000000000000000000000001", "Legacy Fleet", parent_id=home_id, blocks=[
        make_block("40000000000000000000000000000010", "heading_2", "Local conventions"),
        make_block("40000000000000000000000000000011", "code", "wiki-rules: 1\nlog: retired\nmaintenance: off\n"),
        make_block("40000000000000000000000000000012", "paragraph", "Session logs live in docs/sessions/."),
    ])
    r_log = fake.add_page("40000000000000000000000000000003", "Retired Log", parent_id=r_land)

    # Wiki 4: Inline Co (inline index & log on landing page)
    i_land = fake.add_page("50000000000000000000000000000001", "Inline Co", parent_id=home_id, blocks=[
        make_block("50000000000000000000000000000010", "paragraph", "Last updated: 2026-12-01"),
        make_block("50000000000000000000000000000011", "heading_2", "Local conventions"),
        make_block("50000000000000000000000000000012", "code", "wiki-rules: 1\nindex: inline\nlog: inline\nlog_entry: paragraph\n"),
        make_block("50000000000000000000000000000013", "heading_2", "Index"),
        make_block("50000000000000000000000000000014", "bulleted_list_item", rich_text=[rt("Widget API", mention_page=a_doc), rt(" — core overview")]),
        make_block("50000000000000000000000000000015", "heading_2", "Log"),
        make_block("50000000000000000000000000000016", "paragraph", "2026-12-20 — Initial note"),
        make_block("50000000000000000000000000000017", "bulleted_list_item", "Set up inline wiki."),
    ])

    fake.add_table(reg_id, "10000000000000000000000000000020", [
        ["Wiki", "Type", "Scope", "Maintainer", "Status", "Index", "Log"],
        ["Alpha Wiki", "Product", "Main product", "Alex", "Current", [rt("Open", mention_page=a_idx)], [rt("Open", mention_page=a_log)]],
        ["alpha Wiki", "Service · Alpha", "Extension service", "Alex", "Current", [rt("Open", mention_page=al_idx)], [rt("Open", mention_page=al_log)]],
        ["Legacy Fleet", "Service · Ops", "Retired log wiki", "Alex", "Stale", [rt("Open", mention_page=r_land)], [rt("Open", mention_page=r_log)]],
        ["Inline Co", "Company", "Inline index and log", "Alex", "Current", [rt("Open", mention_page=i_land)], [rt("Open", mention_page=i_land)]],
    ])
    fake._register_block(home_id, make_block(reg_id, "child_page", "Index"))
    return fake, {
        "root": root_id,
        "home": home_id,
        "registry": reg_id,
        "alpha_land": a_land,
        "alpha_index": a_idx,
        "alpha_log": a_log,
        "alpha_schema": a_sch,
        "alpha_doc": a_doc,
        "lower_alpha_log": al_log,
        "retired_land": r_land,
        "retired_log": r_log,
        "inline_land": i_land,
    }


class TestStep1WikiCommands(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.home = Path(self.td.name)
        self.env = {"HOME": str(self.home)}
        self.fake, self.ids = build_sample_workspace()

    def _write_config(self, cfg):
        p = self.home / ".config" / "notion-cli" / "wiki.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg), encoding="utf-8")

    def test_token_fallback_config_env_before_hermes(self):
        cfg_env = self.home / ".config" / "notion-cli" / "env"
        cfg_env.parent.mkdir(parents=True, exist_ok=True)
        cfg_env.write_text("NOTION_TOKEN=ntn_from_config_env\n", encoding="utf-8")
        hermes_env = self.home / ".hermes" / ".env"
        hermes_env.parent.mkdir(parents=True, exist_ok=True)
        hermes_env.write_text("NOTION_TOKEN=ntn_from_hermes\n", encoding="utf-8")

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=True):
            with mock.patch.object(nc.subprocess, "run", side_effect=FileNotFoundError):
                tok, src = nc.resolve_token_with_source()
        self.assertEqual(tok, "ntn_from_config_env")
        self.assertIn(".config/notion-cli/env", src)

    def test_read_section_and_max_chars(self):
        code, out, _ = run_cli(
            self.fake,
            ["read", self.ids["alpha_schema"], "--section", "Local conventions"],
            env=self.env,
        )
        self.assertEqual(code, 0)
        self.assertIn("Local conventions", out)
        self.assertIn("Route API questions", out)
        self.assertNotIn("LONG_SCHEMA_BODY_SHOULD_NOT_APPEAR", out)
        self.assertNotIn("TRAILING_SCHEMA_TEXT_SHOULD_NOT_APPEAR", out)
        self.assertIn("notion-cli read", out)

        code2, out2, _ = run_cli(
            self.fake,
            ["read", self.ids["alpha_schema"], "--max-chars", "80"],
            env=self.env,
        )
        self.assertEqual(code2, 0)
        self.assertIn("truncated", out2.lower())
        self.assertIn("notion-cli read", out2)

    def test_wiki_use_and_env_override(self):
        code, out, _ = run_cli(self.fake, ["wiki", "use", self.ids["registry"]], env=self.env)
        self.assertEqual(code, 0, out)
        cfg = json.loads((self.home / ".config/notion-cli/wiki.json").read_text(encoding="utf-8"))
        self.assertEqual(cfg["registry"], self.ids["registry"])

        # NOTION_WIKI_REGISTRY overrides config
        other_reg = self.fake.add_page("60000000000000000000000000000001", "Alt Registry")
        self.fake.add_table(other_reg, "60000000000000000000000000000002", [
            ["Wiki", "Type", "Scope", "Maintainer", "Status", "Index", "Log"],
            ["Override Wiki", "Product", "From env", "Sam", "Current", [rt("Open", mention_page=self.ids["alpha_index"])], [rt("Open", mention_page=self.ids["alpha_log"])]],
        ])
        code2, out2, _ = run_cli(
            self.fake,
            ["wiki", "list"],
            env={**self.env, "NOTION_WIKI_REGISTRY": other_reg},
        )
        self.assertEqual(code2, 0)
        self.assertIn("Override Wiki", out2)
        self.assertNotIn("Alpha Wiki", out2)

    def test_wiki_list_and_extra_private_wikis(self):
        p_idx = self.fake.add_page("70000000000000000000000000000002", "Private Index")
        p_log = self.fake.add_page("70000000000000000000000000000003", "Private Log")
        self._write_config({
            "registry": self.ids["registry"],
            "extra": [{"name": "Personal Lab", "index": p_idx, "log": p_log, "schema": ""}],
            "approvers": [],
        })
        code, out, _ = run_cli(self.fake, ["wiki", "list"], env=self.env)
        self.assertEqual(code, 0)
        self.assertIn("Alpha Wiki", out)
        self.assertIn("Personal Lab", out)
        code_j, out_j, _ = run_cli(self.fake, ["wiki", "list", "--json"], env=self.env)
        self.assertEqual(code_j, 0)
        parsed = json.loads(out_j)
        names = [w["name"] for w in parsed]
        self.assertIn("Alpha Wiki", names)
        self.assertIn("alpha Wiki", names)
        self.assertIn("Personal Lab", names)

    def test_name_resolution_case_collision_exit_3(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        # Exact match succeeds
        c1, o1, _ = run_cli(self.fake, ["wiki", "orient", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 0, o1)
        c2, o2, _ = run_cli(self.fake, ["wiki", "orient", "alpha Wiki"], env=self.env)
        self.assertEqual(c2, 0, o2)
        # Ambiguous case-insensitive match prints candidates and exits 3
        c3, _, e3 = run_cli(self.fake, ["wiki", "orient", "ALPHA WIKI"], env=self.env)
        self.assertEqual(c3, 3)
        self.assertIn("Alpha Wiki", e3)
        self.assertIn("alpha Wiki", e3)

    def test_orient_300_block_log_requests_only_first_page(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        # Add 100 entries x 3 blocks = 300 blocks (newest-first)
        for day_idx in range(100):
            day = 28 - (day_idx % 28)
            month = 12 - (day_idx // 28)
            self.fake._register_block(
                self.ids["alpha_log"],
                make_block(f"21000000000000000000000000{day_idx:04d}01", "heading_2", f"2026-{month:02d}-{day:02d} — Entry {day_idx}"),
            )
            self.fake._register_block(
                self.ids["alpha_log"],
                make_block(f"21000000000000000000000000{day_idx:04d}02", "bulleted_list_item", f"First bullet {day_idx}"),
            )
            self.fake._register_block(
                self.ids["alpha_log"],
                make_block(f"21000000000000000000000000{day_idx:04d}03", "bulleted_list_item", f"Second bullet {day_idx}"),
            )
        self.fake.calls.clear()
        code, out, _ = run_cli(self.fake, ["wiki", "orient", "Alpha Wiki", "--entries", "5"], env=self.env)
        self.assertEqual(code, 0)
        log_calls = [p for m, p, _ in self.fake.calls if m == "GET" and f"/blocks/{self.ids['alpha_log']}/children" in p]
        self.assertEqual(len(log_calls), 1, f"Expected 1 page request for 300-block log, got: {log_calls}")
        self.assertIn("Entry 0", out)
        self.assertIn("Entry 4", out)
        self.assertNotIn("Entry 5", out)
        self.assertIn("Route API questions", out)
        self.assertNotIn("LONG_SCHEMA_BODY_SHOULD_NOT_APPEAR", out)
        # Index line clipped at 160 chars unless --full, keeping link intact
        self.assertIn(self.ids["alpha_doc"], out)
        self.assertIn("--full", out)

        code_full, out_full, _ = run_cli(self.fake, ["wiki", "orient", "Alpha Wiki", "--full"], env=self.env)
        self.assertEqual(code_full, 0)
        self.assertGreater(len(out_full), len(out))

    def test_retired_log_never_requested(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        self.fake.calls.clear()
        code, out, _ = run_cli(self.fake, ["wiki", "orient", "Legacy Fleet"], env=self.env)
        self.assertEqual(code, 0)
        self.assertIn("retired", out.lower())
        retired_calls = [p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p]
        self.assertEqual(retired_calls, [], f"Retired log must never be requested: {retired_calls}")

        # wiki check must also never request retired log
        self.fake.calls.clear()
        c_chk, o_chk, _ = run_cli(self.fake, ["wiki", "check", "Legacy Fleet"], env=self.env)
        self.assertEqual(c_chk, 0, o_chk)
        retired_calls2 = [p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p]
        self.assertEqual(retired_calls2, [])

        # wiki recent must also never request retired log
        self.fake.calls.clear()
        c_rec, o_rec, _ = run_cli(self.fake, ["wiki", "recent", "Legacy Fleet"], env=self.env)
        self.assertEqual(c_rec, 0, o_rec)
        retired_calls3 = [p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p]
        self.assertEqual(retired_calls3, [])

    def test_orient_and_log_inline_wiki(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        code, out, _ = run_cli(self.fake, ["wiki", "orient", "Inline Co"], env=self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("2026-12-20 — Initial note", out)
        self.assertIn("Widget API", out)

        entry = self.home / "inline_entry.md"
        entry.write_text("## 2026-12-28 — Inline update\n- Added a new note.\n", encoding="utf-8")
        c_log, o_log, _ = run_cli(self.fake, ["wiki", "log", "Inline Co", "--file", str(entry)], env=self.env)
        self.assertEqual(c_log, 0, o_log)
        kids = self.fake.children[self.ids["inline_land"]]
        texts = [nc.rich_text_to_str(b[b["type"]].get("rich_text", [])) for b in kids if b["type"] != "divider"]
        idx_log_h = texts.index("Log")
        self.assertEqual(kids[idx_log_h + 1]["type"], "paragraph")
        self.assertIn("2026-12-28 — Inline update", texts[idx_log_h + 1])
        self.assertIn("2026-12-20 — Initial note", texts[idx_log_h + 3])

    def test_wiki_log_header_callout_readback_and_last_updated(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        self.fake._register_block(self.ids["alpha_log"], make_block("22000000000000000000000000000001", "paragraph", "Chronological log."))
        self.fake._register_block(self.ids["alpha_log"], make_block("22000000000000000000000000000002", "paragraph", "Last updated: 2026-12-10"))
        self.fake._register_block(self.ids["alpha_log"], make_block("22000000000000000000000000000003", "callout", "Older entries archived"))
        self.fake._register_block(self.ids["alpha_log"], make_block("22000000000000000000000000000004", "heading_2", "2026-12-20 — Earlier entry"))
        self.fake._register_block(self.ids["alpha_log"], make_block("22000000000000000000000000000005", "bulleted_list_item", "Old bullet"))

        entry = self.home / "entry.md"
        entry.write_text("## 2026-12-28 — New feature\n- Shipped widget v2.\n", encoding="utf-8")

        # Dry run writes nothing
        self.fake.calls.clear()
        c_dry, o_dry, _ = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(entry), "--dry-run"], env=self.env)
        self.assertEqual(c_dry, 0, o_dry)
        muts = [m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")]
        self.assertEqual(muts, [])

        # Real write places entry directly below callout and above 2026-12-20
        c_ok, o_ok, _ = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(entry)], env=self.env)
        self.assertEqual(c_ok, 0, o_ok)
        kids = self.fake.children[self.ids["alpha_log"]]
        self.assertEqual(kids[0]["type"], "paragraph")
        self.assertIn("Last updated:", nc.rich_text_to_str(kids[1]["paragraph"]["rich_text"]))
        self.assertNotIn("2026-12-10", nc.rich_text_to_str(kids[1]["paragraph"]["rich_text"]))
        self.assertEqual(kids[2]["type"], "callout")
        self.assertEqual(kids[3]["type"], "heading_2")
        self.assertIn("2026-12-28 — New feature", nc.rich_text_to_str(kids[3]["heading_2"]["rich_text"]))
        self.assertIn("2026-12-20 — Earlier entry", nc.rich_text_to_str(kids[5]["heading_2"]["rich_text"]))
        # Read-back prints neighbours
        self.assertIn("Older entries archived", o_ok)
        self.assertIn("2026-12-20 — Earlier entry", o_ok)

        # Duplicate entry rejected with exit 4
        c_dup, _, e_dup = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(entry)], env=self.env)
        self.assertEqual(c_dup, 4)
        self.assertIn("duplicate", e_dup.lower())

    def test_wiki_log_month_group_and_per_day_and_oldest_first(self):
        # Month-grouped wiki
        m_land = self.fake.add_page("80000000000000000000000000000001", "Monthly Wiki", parent_id=self.ids["home"], blocks=[
            make_block("80000000000000000000000000000010", "heading_2", "Local conventions"),
            make_block("80000000000000000000000000000011", "code", "wiki-rules: 1\nlog_group: month\nlog_entry: paragraph\n"),
        ])
        m_idx = self.fake.add_page("80000000000000000000000000000002", "Index", parent_id=m_land)
        m_log = self.fake.add_page("80000000000000000000000000000003", "Log", parent_id=m_land, blocks=[
            make_block("80000000000000000000000000000020", "divider", ""),
            make_block("80000000000000000000000000000021", "heading_2", "2026-11"),
            make_block("80000000000000000000000000000022", "paragraph", "2026-11-15 — Old month"),
        ])

        # Per-day oldest-first wiki
        d_land = self.fake.add_page("81000000000000000000000000000001", "Daily Wiki", parent_id=self.ids["home"], blocks=[
            make_block("81000000000000000000000000000010", "heading_2", "Local conventions"),
            make_block("81000000000000000000000000000011", "code", "wiki-rules: 1\nlog_order: oldest-first\nlog_day: per-day\nlog_entry: heading_3\n"),
        ])
        d_idx = self.fake.add_page("81000000000000000000000000000002", "Index", parent_id=d_land)
        d_log = self.fake.add_page("81000000000000000000000000000003", "Log", parent_id=d_land, blocks=[
            make_block("81000000000000000000000000000020", "heading_3", "2026-12-28"),
            make_block("81000000000000000000000000000021", "bulleted_list_item", "Morning item"),
        ])

        self._write_config({
            "registry": self.ids["registry"],
            "extra": [
                {"name": "Monthly Wiki", "index": m_idx, "log": m_log, "schema": m_land},
                {"name": "Daily Wiki", "index": d_idx, "log": d_log, "schema": d_land},
            ],
            "approvers": [],
        })

        e1 = self.home / "m.md"
        e1.write_text("## 2026-12-28 — December release\n- Shipped.\n", encoding="utf-8")
        c1, o1, _ = run_cli(self.fake, ["wiki", "log", "Monthly Wiki", "--file", str(e1)], env=self.env)
        self.assertEqual(c1, 0, o1)
        m_texts = [nc.rich_text_to_str(b[b["type"]].get("rich_text", [])) for b in self.fake.children[m_log] if b["type"] != "divider"]
        self.assertEqual(m_texts[0], "2026-12")
        self.assertEqual(m_texts[1], "2026-12-28 — December release")
        self.assertEqual(m_texts[3], "2026-11")

        e2 = self.home / "d.md"
        e2.write_text("## 2026-12-28 — Afternoon work\n- Afternoon item.\n", encoding="utf-8")
        c2, o2, _ = run_cli(self.fake, ["wiki", "log", "Daily Wiki", "--file", str(e2)], env=self.env)
        self.assertEqual(c2, 0, o2)
        d_blocks = self.fake.children[d_log]
        # Only one heading for 2026-12-28, with both bullets under it
        h3s = [b for b in d_blocks if b["type"] == "heading_3"]
        self.assertEqual(len(h3s), 1)
        bullets = [nc.rich_text_to_str(b["bulleted_list_item"]["rich_text"]) for b in d_blocks if b["type"] == "bulleted_list_item"]
        self.assertEqual(bullets, ["Morning item", "Afternoon item."])

    def test_wiki_log_validation_length_and_readback_failure(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        # Missing date
        bad = self.home / "bad.md"
        bad.write_text("## Undated title\n- bullet\n", encoding="utf-8")
        c1, _, _ = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(bad)], env=self.env)
        self.assertEqual(c1, 4)

        # >1200 warns, >2500 refuses unless --allow-long
        warn_f = self.home / "warn.md"
        warn_f.write_text("## 2026-12-27 — Medium\n- " + ("a" * 1300) + "\n", encoding="utf-8")
        c_w, _, e_w = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(warn_f)], env=self.env)
        self.assertEqual(c_w, 0)
        self.assertIn("warning", e_w.lower())

        long_f = self.home / "long.md"
        long_f.write_text("## 2026-12-28 — Huge\n- " + ("b" * 2600) + "\n", encoding="utf-8")
        c_l, _, e_l = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(long_f)], env=self.env)
        self.assertEqual(c_l, 4)
        self.assertIn("page", e_l.lower())

        # --allow-long overrides
        c_al, _, _ = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(long_f), "--allow-long"], env=self.env)
        self.assertEqual(c_al, 0)

        # Read-back failure exits 5
        self.fake.read_back_corrupt = True
        rb_f = self.home / "rb.md"
        rb_f.write_text("## 2026-12-29 — Corrupt\n- test\n", encoding="utf-8")
        c_rb, _, e_rb = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(rb_f)], env=self.env)
        self.assertEqual(c_rb, 5)
        self.assertIn("Corrupt", e_rb)

    def test_wiki_init_home_and_init_no_duplicates_and_failure_report(self):
        fresh_parent = self.fake.add_page("85000000000000000000000000000001", "Clean Parent")
        c1, o1, _ = run_cli(self.fake, ["wiki", "init-home", fresh_parent], env=self.env)
        self.assertEqual(c1, 0, o1)
        cfg = json.loads((self.home / ".config/notion-cli/wiki.json").read_text(encoding="utf-8"))
        self.assertTrue(cfg["registry"])

        # Second run refuses duplicate
        c2, _, _ = run_cli(self.fake, ["wiki", "init-home", fresh_parent], env=self.env)
        self.assertEqual(c2, 4)

        # init creates wiki and adds registry row last
        c3, o3, _ = run_cli(
            self.fake,
            ["wiki", "init", "Beacon", "--type", "Product", "--scope", "Telemetry platform"],
            env=self.env,
        )
        self.assertEqual(c3, 0, o3)
        c_list, o_list, _ = run_cli(self.fake, ["wiki", "list"], env=self.env)
        self.assertEqual(c_list, 0)
        self.assertIn("Beacon", o_list)

        # Second init refuses duplicate
        c4, _, _ = run_cli(
            self.fake,
            ["wiki", "init", "Beacon", "--type", "Product", "--scope", "Telemetry platform"],
            env=self.env,
        )
        self.assertEqual(c4, 4)

    def test_wiki_check(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        code, out, _ = run_cli(self.fake, ["wiki", "check"], env=self.env)
        self.assertEqual(code, 0, out)
        self.assertIn("PASS", out)
        self.assertIn("Alpha Wiki", out)
        self.assertIn("Legacy Fleet", out)

    def test_wiki_log_ambiguous_and_retired_rejected(self):
        # Inline page without a Log heading
        no_log_pg = self.fake.add_page("86000000000000000000000000000001", "Broken Inline", blocks=[
            make_block("86000000000000000000000000000010", "heading_2", "Local conventions"),
            make_block("86000000000000000000000000000011", "code", "wiki-rules: 1\nindex: inline\nlog: inline\n"),
            make_block("86000000000000000000000000000012", "heading_2", "Index"),
        ])
        # Order conflict: newest-first rule, oldest-first entries
        self.fake._register_block(self.ids["alpha_log"], make_block("86000000000000000000000000000021", "heading_2", "2026-10-01 — Old"))
        self.fake._register_block(self.ids["alpha_log"], make_block("86000000000000000000000000000022", "heading_2", "2026-12-01 — New"))
        self._write_config({
            "registry": self.ids["registry"],
            "extra": [{"name": "Broken Inline", "index": no_log_pg, "log": no_log_pg, "schema": no_log_pg}],
            "approvers": [],
        })
        ent = self.home / "amb.md"
        ent.write_text("## 2026-12-28 — Test\n- item\n", encoding="utf-8")

        c1, _, _ = run_cli(self.fake, ["wiki", "log", "Broken Inline", "--file", str(ent)], env=self.env)
        self.assertEqual(c1, 4)

        c2, _, e2 = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(ent)], env=self.env)
        self.assertEqual(c2, 4)
        self.assertIn("oldest-first", e2)

        self.fake.calls.clear()
        c3, _, e3 = run_cli(self.fake, ["wiki", "log", "Legacy Fleet", "--file", str(ent)], env=self.env)
        self.assertEqual(c3, 4)
        self.assertIn("retired", e3.lower())
        self.assertEqual([p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p], [])

    def test_wiki_init_partial_failure_prints_ids_and_skips_registry(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        # Fail on the 3rd POST /pages call (landing=1, Index=2, Log=3 fails)
        orig_req = self.fake.request
        post_count = {"n": 0}

        def failing_req(method, path, body=None, **kw):
            if method == "POST" and path == "/pages":
                post_count["n"] += 1
                if post_count["n"] == 3:
                    raise nc.NotionAPIError(500, method, path, "simulated failure")
            return orig_req(method, path, body, **kw)

        with mock.patch.object(self.fake, "request", side_effect=failing_req):
            code, _, err = run_cli(
                self.fake,
                ["wiki", "init", "PartialWiki", "--type", "Product", "--scope", "Test"],
                env=self.env,
            )
        self.assertEqual(code, 1)
        self.assertIn("landing", err)
        self.assertIn("index", err)
        self.assertIn("Next step", err)
        # Registry must NOT contain PartialWiki
        c_list, o_list, _ = run_cli(self.fake, ["wiki", "list"], env=self.env)
        self.assertEqual(c_list, 0)
        self.assertNotIn("PartialWiki", o_list)

    def test_wiki_recent_all_wikis(self):
        self._write_config({"registry": self.ids["registry"], "extra": [], "approvers": []})
        self.fake._register_block(self.ids["alpha_log"], make_block("87000000000000000000000000000001", "heading_2", "2026-12-25 — Recent alpha"))
        self.fake.calls.clear()
        code, out, _ = run_cli(self.fake, ["wiki", "recent"], env=self.env)
        self.assertEqual(code, 0)
        self.assertIn("2026-12-25 — Recent alpha", out)
        self.assertIn("2026-12-20 — Initial note", out)
        self.assertIn("retired", out.lower())
        self.assertEqual([p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p], [])


if __name__ == "__main__":
    unittest.main()
