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
        self.databases = {}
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
            if pid in self.databases:
                if raise_on_error:
                    raise nc.NotionAPIError(400, method, path, f"Provided ID {pid} is a database, not a page.")
                raise SystemExit(1)
            if pid not in self.pages:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Page not found")
                raise SystemExit(1)
            return json.loads(json.dumps(self.pages[pid]))

        if method == "GET" and clean_path.startswith("/databases/"):
            did = nc.hex32(clean_path[len("/databases/"):])
            if did not in self.databases:
                if raise_on_error:
                    raise nc.NotionAPIError(404, method, path, "Database not found")
                raise SystemExit(1)
            return json.loads(json.dumps(self.databases[did]))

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
            # Enforce Notion's 2,000-char rich_text text span limit on writes
            def _check_spans(blks):
                for blk in blks:
                    bt = blk.get("type", "")
                    bd = blk.get(bt) or {}
                    if isinstance(bd, dict):
                        for sp in bd.get("rich_text", []):
                            if sp.get("type") == "text" and len((sp.get("text") or {}).get("content", "")) > 2000:
                                if raise_on_error:
                                    raise nc.NotionAPIError(400, method, path, "rich_text.text.content exceeds 2000 chars")
                                raise SystemExit(1)
                        if bd.get("children"):
                            _check_spans(bd["children"])
            _check_spans(body.get("children", []))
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
            # Mimic real Notion API: PATCH with `after` or `position: start` returns
            # the newly added blocks PLUS subsequent pre-existing sibling blocks (up to 100).
            if (pos == "start" or after) and added and not self.read_back_corrupt:
                all_cur = [x for x in self.children.get(bid, []) if not x.get("archived")]
                first_new_idx = next((i for i, x in enumerate(all_cur) if x["id"] == added[0]["id"]), 0)
                returned = all_cur[first_new_idx : first_new_idx + 100]
            else:
                returned = added
            return {"object": "list", "results": json.loads(json.dumps(returned))}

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
                def _norm_rt(spans):
                    for span in spans:
                        if "plain_text" not in span:
                            if span.get("type") == "text":
                                span["plain_text"] = (span.get("text") or {}).get("content", "")
                            elif span.get("type") == "mention":
                                m = span.get("mention") or {}
                                if m.get("type") == "page":
                                    mpid = nc.hex32((m.get("page") or {}).get("id", ""))
                                    span["plain_text"] = (
                                        nc.extract_title(self.pages[mpid]) if mpid in self.pages else "link"
                                    )
                                else:
                                    span["plain_text"] = "link"

                for k, v in body[btype].items():
                    if k == "rich_text":
                        _norm_rt(v)
                    elif k == "cells":
                        for cell in v:
                            if isinstance(cell, list):
                                _norm_rt(cell)
                    blk[btype][k] = v
                self._seq += 1
                blk["last_edited_time"] = f"2026-12-28T10:{(self._seq // 60) % 60:02d}:{self._seq % 60:02d}.000Z"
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
        # Verify ```text fences map to Notion's valid "plain text" language
        code_blks = nc.md_to_blocks("```text\nwiki-rules: 1\n```\n")
        self.assertEqual(code_blks[0]["code"]["language"], "plain text")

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


class TestStep2HealthTidyAndMaintenance(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.home = Path(self.td.name)
        self.env = {"HOME": str(self.home)}
        self.fake, self.ids = build_sample_workspace()
        self._write_config({
            "registry": self.ids["registry"],
            "extra": [],
            "approvers": ["11111111111111111111111111111188"],
        })

    def _write_config(self, cfg):
        p = self.home / ".config" / "notion-cli" / "wiki.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg), encoding="utf-8")

    def _populate_same_month_over_budget_log(self, log_id, entry_count=12, chars_per_entry=3200):
        """Fill a Log with entries all in December 2026 exceeding 30,000 chars."""
        self.fake.children[log_id] = []
        self.fake._register_block(log_id, make_block("31000000000000000000000000000001", "paragraph", "Chronological log."))
        for idx in range(entry_count):
            day = 28 - idx
            h_id = f"31000000000000000000000000{idx:04d}01"
            sub_id = f"31000000000000000000000000{idx:04d}02"
            b_id = f"31000000000000000000000000{idx:04d}03"
            self.fake._register_block(log_id, make_block(h_id, "heading_2", f"2026-12-{day:02d} — December Entry {idx}"))
            # Undated sub-heading inside the entry (must stay with entry!)
            self.fake._register_block(log_id, make_block(sub_id, "heading_3", f"Details {idx}"))
            self.fake._register_block(log_id, make_block(b_id, "bulleted_list_item", f"Payload {idx}: " + ("x" * chars_per_entry)))
        # Add a child_page block at the bottom that cannot be copied and must stay live
        self.fake._register_block(log_id, make_block("31000000000000000000000000009999", "child_page", "Legacy Volume"))

    def test_wiki_health_checks_all_budgets_and_skips_maintenance_off(self):
        # Set up over-budget conditions on Alpha Wiki
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=11, chars_per_entry=3200)
        # Misplaced older entry inserted above newer one
        self.fake._register_block(
            self.ids["alpha_log"],
            make_block("31000000000000000000000000008881", "heading_2", "2026-11-01 — Out of order"),
            pos="start",
        )
        # Orphan page not in Index
        orphan_id = self.fake.add_page("20000000000000000000000000000099", "Orphan Spec", parent_id=self.ids["alpha_land"], blocks=[
            make_block("20000000000000000000000000000991", "paragraph", "Explains orphan protocol clearly."),
        ])
        self.fake._register_block(self.ids["alpha_land"], make_block(orphan_id, "child_page", "Orphan Spec"))
        # Oversized Plan page (>15,000 chars) + duplicate Current series (Plan exempt from 60-day rule)
        stale_big = self.fake.add_page(
            "20000000000000000000000000000098",
            "Plan v1.6",
            parent_id=self.ids["alpha_land"],
            last_edited_time="2026-08-01T00:00:00.000Z",
            blocks=[
                make_block("20000000000000000000000000000981", "paragraph", "*Type: Plan · Status: Current*"),
                make_block("20000000000000000000000000000982", "paragraph", "z" * 16000),
            ],
        )
        v2_page = self.fake.add_page(
            "20000000000000000000000000000097",
            "Plan v2.0",
            parent_id=self.ids["alpha_land"],
            last_edited_time="2026-12-20T00:00:00.000Z",
            blocks=[make_block("20000000000000000000000000000971", "paragraph", "*Type: Plan · Status: Current*")],
        )
        # Stale Current Concept page (>60 days)
        stale_concept = self.fake.add_page(
            "20000000000000000000000000000096",
            "Routing Concept",
            parent_id=self.ids["alpha_land"],
            last_edited_time="2026-08-01T00:00:00.000Z",
            blocks=[make_block("20000000000000000000000000000961", "paragraph", "*Type: Concept · Status: Current*")],
        )
        self.fake._register_block(self.ids["alpha_land"], make_block(stale_big, "child_page", "Plan v1.6"))
        self.fake._register_block(self.ids["alpha_land"], make_block(v2_page, "child_page", "Plan v2.0"))
        self.fake._register_block(self.ids["alpha_land"], make_block(stale_concept, "child_page", "Routing Concept"))

        # Index with >10 sessions, broken link, series duplicate Current, >200 char line
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000201", "bulleted_list_item", rich_text=[rt("Plan v1.6", mention_page=stale_big), rt(" — CURRENT")]))
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000202", "bulleted_list_item", rich_text=[rt("Plan v2.0", mention_page=v2_page), rt(" — CURRENT")]))
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000204", "bulleted_list_item", rich_text=[rt("Routing Concept", mention_page=stale_concept)]))
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000203", "bulleted_list_item", rich_text=[rt("Dead Link", mention_page="dead0000000000000000000000000001")]))
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000210", "heading_2", "Sessions"))
        for s_idx in range(12):
            self.fake._register_block(self.ids["alpha_index"], make_block(f"20000000000000000000000000021{s_idx:03d}", "bulleted_list_item", f"2026-12-{28 - s_idx:02d} — Session {s_idx}"))

        self.fake.calls.clear()
        code, out, _ = run_cli(self.fake, ["wiki", "health", "--all", "--json"], env=self.env)
        self.assertEqual(code, 0, out)
        # Zero mutating calls
        self.assertEqual([m for m, _, _ in self.fake.calls if m in ("PATCH", "DELETE")], [])
        # Retired log never requested
        self.assertEqual([p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p], [])
        report = json.loads(out)
        self.assertFalse(report["clean"])
        by_name = {w["name"]: w for w in report["wikis"]}
        self.assertTrue(by_name["Legacy Fleet"]["skipped"])
        kinds = {i["kind"] for i in by_name["Alpha Wiki"]["issues"]}
        for expected in (
            "log_over_budget",
            "log_out_of_order",
            "index_line_too_long",
            "sessions_over_budget",
            "page_over_budget",
            "current_page_stale",
            "missing_index_line",
            "broken_index_link",
            "duplicate_current_series",
        ):
            self.assertIn(expected, kinds, f"Missing health issue {expected}; got {kinds}")

    def test_wiki_tidy_trims_same_month_log_keeps_5_repairs_index_and_is_idempotent(self):
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=12, chars_per_entry=3200)
        # Add orphan page, >10 sessions, and scattered archive links in Index
        orphan_id = self.fake.add_page("20000000000000000000000000000099", "Orphan Spec", parent_id=self.ids["alpha_land"], blocks=[
            make_block("20000000000000000000000000000991", "paragraph", "*Type: Concept*"),
            make_block("20000000000000000000000000000992", "paragraph", "First real sentence explaining the spec. Second sentence."),
        ])
        self.fake._register_block(self.ids["alpha_land"], make_block(orphan_id, "child_page", "Orphan Spec"))
        old_arc = self.fake.add_page("20000000000000000000000000000088", "Log Archive — 2026-09", parent_id=self.ids["alpha_land"])
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000288", "bulleted_list_item", rich_text=[rt("Log Archive — 2026-09", mention_page=old_arc)]))
        self.fake._register_block(self.ids["alpha_index"], make_block("20000000000000000000000000000210", "heading_2", "Sessions"))
        for s_idx in range(13):
            self.fake._register_block(self.ids["alpha_index"], make_block(f"20000000000000000000000000021{s_idx:03d}", "bulleted_list_item", f"2026-12-{28 - s_idx:02d} — Session {s_idx}"))

        # Dry run makes zero mutations
        self.fake.calls.clear()
        c_dry, o_dry, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki", "--dry-run"], env=self.env)
        self.assertEqual(c_dry, 0, o_dry)
        self.assertEqual([m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")], [])

        # Real run repairs everything
        c_run, o_run, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c_run, 0, o_run)

        live_log = [b for b in self.fake.children[self.ids["alpha_log"]] if not b.get("archived")]
        live_entries = nc.segment_log_blocks(live_log, nc.DEFAULT_WIKI_RULES)["entries"]
        self.assertGreaterEqual(len(live_entries), 5)
        live_chars = len("\n".join(nc.render_blocks(live_log, show_ids=False, max_depth=1)))
        self.assertLessEqual(live_chars, 20000)
        # Child page block stayed live
        self.assertTrue(any(b["type"] == "child_page" for b in live_log))
        # Orphan page now linked in Index with its first sentence
        idx_text = "\n".join(nc.render_blocks([b for b in self.fake.children[self.ids["alpha_index"]] if not b.get("archived")]))
        self.assertIn(orphan_id, idx_text)
        self.assertIn("First real sentence explaining the spec.", idx_text)
        # Archive hub page exists with one link in Index
        self.assertIn("Archive", idx_text)
        # Session archive exists and Sessions has <= 10 entries
        idx_live = [b for b in self.fake.children[self.ids["alpha_index"]] if not b.get("archived")]
        sess_sec, _ = nc.slice_section_blocks(idx_live, "Sessions")
        sess_items = [b for b in sess_sec[1:] if b["type"] in ("bulleted_list_item", "paragraph") and "Session " in nc._block_plain_text(b)]
        self.assertLessEqual(len(sess_items), 10)
        # Every entry 0..11 exists exactly once across live Log + new archive page
        all_entry_titles = [e["heading_text"] for e in live_entries]
        for pid, pg in self.fake.pages.items():
            t = nc.extract_title(pg)
            if t.startswith("Log Archive — 2026-12"):
                arc_blocks = [b for b in self.fake.children[pid] if not b.get("archived")]
                arc_entries = nc.segment_log_blocks(arc_blocks, nc.DEFAULT_WIKI_RULES)["entries"]
                all_entry_titles.extend(e["heading_text"] for e in arc_entries)
                # Undated sub-heading stayed with its archived entry
                arc_types = [b["type"] for b in arc_blocks]
                self.assertIn("heading_3", arc_types)
        self.assertEqual(len(all_entry_titles), 12)
        self.assertEqual(len(set(all_entry_titles)), 12)

        # Second run on clean wiki makes ZERO writes!
        self.fake.calls.clear()
        c_rep, o_rep, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c_rep, 0, o_rep)
        muts2 = [m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")]
        self.assertEqual(muts2, [], f"Second tidy run should make zero writes, got: {muts2}")

    def test_wiki_tidy_moves_misplaced_log_entry(self):
        self.fake.children[self.ids["alpha_log"]] = []
        self.fake._register_block(self.ids["alpha_log"], make_block("32000000000000000000000000000001", "heading_2", "2026-12-20 — Middle"))
        self.fake._register_block(self.ids["alpha_log"], make_block("32000000000000000000000000000002", "bulleted_list_item", "Middle detail"))
        self.fake._register_block(self.ids["alpha_log"], make_block("32000000000000000000000000000003", "heading_2", "2026-12-25 — Newest stuck below"))
        self.fake._register_block(self.ids["alpha_log"], make_block("32000000000000000000000000000004", "bulleted_list_item", "Newest detail"))
        self.fake._register_block(self.ids["alpha_log"], make_block("32000000000000000000000000000005", "heading_2", "2026-12-10 — Oldest"))

        code, out, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(code, 0, out)
        live = [b for b in self.fake.children[self.ids["alpha_log"]] if not b.get("archived")]
        entries = nc.segment_log_blocks(live, nc.DEFAULT_WIKI_RULES)["entries"]
        self.assertEqual([e["date"].isoformat() for e in entries], ["2026-12-25", "2026-12-20", "2026-12-10"])

    def test_wiki_tidy_hash_mismatch_deletes_nothing_and_removes_copy(self):
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=12, chars_per_entry=3200)
        before_ids = [b["id"] for b in self.fake.children[self.ids["alpha_log"]]]

        # Corrupt the archive copy on read-back so hash fails
        orig_canon = nc.canonical_blocks_digest
        call_n = {"n": 0}

        def bad_digest(blocks):
            call_n["n"] += 1
            cnt, sha = orig_canon(blocks)
            if call_n["n"] == 2:
                return cnt, "0" * 64
            return cnt, sha

        with mock.patch.object(nc, "canonical_blocks_digest", side_effect=bad_digest):
            code, out, err = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(code, 6)
        combined = out + err
        self.assertIn("Wiki tidy failed for: Alpha Wiki.", combined)
        self.assertIn("The live page did not change.", combined)
        # Live Log must have 0 deleted blocks!
        after_ids = [b["id"] for b in self.fake.children[self.ids["alpha_log"]] if not b.get("archived")]
        self.assertEqual(before_ids, after_ids)
        # Unverified archive copy must be archived (removed)
        arc_pages = [p for p in self.fake.pages.values() if nc.extract_title(p).startswith("Log Archive")]
        self.assertTrue(all(p["archived"] for p in arc_pages))

    def test_wiki_tidy_skips_deleting_block_edited_during_run(self):
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=12, chars_per_entry=3200)
        watched_id = "31000000000000000000000000001103"  # oldest entry bullet
        orig_req = self.fake.request

        def mutate_on_get(method, path, body=None, **kw):
            if method == "GET" and watched_id in path:
                self.fake.blocks[watched_id]["last_edited_time"] = "2026-12-28T23:59:59.000Z"
            return orig_req(method, path, body, **kw)

        with mock.patch.object(self.fake, "request", side_effect=mutate_on_get):
            code, out, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(code, 0, out)
        self.assertFalse(self.fake.blocks[watched_id]["archived"], "Modified block must not be deleted")

    def test_wiki_tidy_concurrent_lock_stops_second_run(self):
        # Put a fresh lock in Alpha Wiki's Schema code block
        self.fake.blocks["20000000000000000000000000000043"]["code"]["rich_text"] = [
            rt(f"wiki-rules: 1\nlog_order: newest-first\ntidy_lock: {nc._utc_now().strftime('%Y-%m-%dT%H:%M:%SZ')} otherhost\n")
        ]
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=12, chars_per_entry=3200)
        before_count = len(self.fake.children[self.ids["alpha_log"]])

        code, out, err = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(code, 6)
        self.assertIn("lock", (out + err).lower())
        self.assertEqual(len([b for b in self.fake.children[self.ids["alpha_log"]] if not b.get("archived")]), before_count)

    def test_wiki_tidy_halfway_stop_then_failed_resume_preserves_every_entry_once(self):
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=12, chars_per_entry=3200)
        orig_req = self.fake.request
        del_count = {"n": 0}

        def crash_mid_delete(method, path, body=None, **kw):
            if method == "DELETE":
                del_count["n"] += 1
                if del_count["n"] >= 4:
                    raise nc.NotionAPIError(503, method, path, "service unavailable")
            return orig_req(method, path, body, **kw)

        with mock.patch.object(nc, "TIDY_RETRY_WAIT_SECONDS", 0):
            with mock.patch.object(self.fake, "request", side_effect=crash_mid_delete):
                code1, out1, err1 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)

        self.assertEqual(code1, 6)
        combined1 = out1 + err1
        self.assertIn("Wiki tidy failed for: Alpha Wiki.", combined1)
        self.assertIn("The archive copy is complete.", combined1)
        self.assertIn("old entries are still on the live page.", combined1)
        self.assertIn("notion-cli wiki tidy --failed", combined1)

        # Resume with --failed
        code2, out2, _ = run_cli(self.fake, ["wiki", "tidy", "--failed"], env=self.env)
        self.assertEqual(code2, 0, out2)

        # Failure records cleared in BOTH places
        state = json.loads((self.home / ".config/notion-cli/tidy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["failed"], {})
        schema_code = nc._block_plain_text(self.fake.blocks["20000000000000000000000000000043"])
        self.assertNotIn("tidy_failed:", schema_code)

        # Every entry 0..11 exists ONCE across live Log + archive
        live_log = [b for b in self.fake.children[self.ids["alpha_log"]] if not b.get("archived")]
        titles = [e["heading_text"] for e in nc.segment_log_blocks(live_log, nc.DEFAULT_WIKI_RULES)["entries"]]
        arc_pages = [p for p in self.fake.pages.values() if nc.extract_title(p).startswith("Log Archive — 2026-12") and not p["archived"]]
        self.assertEqual(len(arc_pages), 1, "Must reuse same archive page, not create a second")
        arc_blocks = [b for b in self.fake.children[arc_pages[0]["id"]] if not b.get("archived")]
        titles.extend(e["heading_text"] for e in nc.segment_log_blocks(arc_blocks, nc.DEFAULT_WIKI_RULES)["entries"])
        self.assertEqual(len(titles), 12)
        self.assertEqual(len(set(titles)), 12)

    def test_review_safety_invariants_all_14_defects(self):
        # 1. Nested uncopiable child_page protects parent from deletion
        nested_parent = make_block(
            "33000000000000000000000000000001",
            "bulleted_list_item",
            "Parent with child page",
            children=[make_block("33000000000000000000000000000002", "child_page", "Keep Me")],
        )
        nested_parent["children"] = [make_block("33000000000000000000000000000002", "child_page", "Keep Me")]
        self.assertFalse(nc._is_copiable_block(nested_parent))

        # 2. Archive pointer callout at bottom is NOT swallowed into last entry
        # 3. Dated body paragraph / heading_3 inside heading_2 entry does NOT split entry
        sample_log = [
            make_block("33000000000000000000000000000010", "heading_2", "2026-12-25 — Real entry"),
            make_block("33000000000000000000000000000011", "heading_3", "2026-10-01 — Historical reference"),
            make_block("33000000000000000000000000000012", "paragraph", "2026-09-01: earlier baseline note"),
            make_block("33000000000000000000000000000013", "callout", "Older entries archived -> Log Archive"),
        ]
        seg = nc.segment_log_blocks(sample_log, nc.DEFAULT_WIKI_RULES)
        self.assertEqual(len(seg["entries"]), 1)
        self.assertEqual(len(seg["entries"][0]["blocks"]), 3)
        self.assertEqual(len(seg["standing_blocks"]), 1)

        # 4. Concurrent edit on nested child skips deleting parent
        p_blk = make_block("33000000000000000000000000000020", "bulleted_list_item", "Outer", last_edited_time="2026-12-20T10:00:00.000Z")
        c_blk = make_block("33000000000000000000000000000021", "bulleted_list_item", "Inner", last_edited_time="2026-12-20T10:00:00.000Z")
        p_blk["bulleted_list_item"]["children"] = [c_blk]
        self.fake._register_block(self.ids["alpha_log"], p_blk)
        # Snapshot before edit
        snap_tree = [b for b in self.fake.children[self.ids["alpha_log"]] if b["id"] == "33000000000000000000000000000020"][0]
        snap_tree["children"] = self.fake.children["33000000000000000000000000000020"]
        child_times = nc._snapshot_child_edited_times(snap_tree)
        # Edit child timestamp without touching parent timestamp
        self.fake.blocks["33000000000000000000000000000021"]["last_edited_time"] = "2026-12-28T23:59:59.000Z"
        with mock.patch.object(nc, "api_request", side_effect=self.fake.request):
            st = nc._safe_delete_block("33000000000000000000000000000020", "2026-12-20T10:00:00.000Z", child_edited_times=child_times)
        self.assertEqual(st, "skipped_modified")
        self.assertFalse(self.fake.blocks["33000000000000000000000000000020"]["archived"])

        # 5. >2,000-char rich_text block chunks <= 1900 on write while keeping canonical digest identical
        big_blk = make_block("33000000000000000000000000000030", "paragraph", rich_text=[rt("a" * 1500), rt("a" * 1500)])
        for_write = nc.strip_block_for_copy(big_blk, for_canonical=False)
        for sp in for_write["paragraph"]["rich_text"]:
            self.assertLessEqual(len(sp["text"]["content"]), nc.MAX_TEXT_SPAN)
        self.assertEqual(nc.canonical_blocks_digest([big_blk]), nc.canonical_blocks_digest([for_write]))

        # 6. Exact-set wiki compare catches dropped #4 despite #42, $10 despite $100, $1.5M vs $1.5k, url prefix
        o_f = self.home / "cmp_old.md"
        n_f = self.home / "cmp_new.md"
        o_f.write_text("PR #4 and PR #42, $10 and $100, $1.5M, https://example.com/a and https://example.com/ab\n", encoding="utf-8")
        n_f.write_text("PR #42, $100, $1.5k, https://example.com/ab\n", encoding="utf-8")
        c_cmp, o_cmp, _ = run_cli(self.fake, ["wiki", "compare", str(o_f), str(n_f), "--json"], env=self.env)
        self.assertEqual(c_cmp, 1)
        d_cmp = json.loads(o_cmp)
        self.assertIn("#4", d_cmp["prs"])
        self.assertIn("$10", d_cmp["amounts"])
        self.assertIn("$1.5M", d_cmp["amounts"])
        self.assertIn("https://example.com/a", d_cmp["urls"])

        # 7. Global "all wikis" outage is ACTUALLY retried on `wiki tidy --failed` (not silently dropped!)
        def all_down(method, path, body=None, **kw):
            raise nc.NotionAPIError(None, method, path, "offline", is_network=True)

        with mock.patch.object(nc, "TIDY_RETRY_WAIT_SECONDS", 0):
            with mock.patch.object(self.fake, "request", side_effect=all_down):
                c_down, _, _ = run_cli(self.fake, ["wiki", "tidy", "--all"], env=self.env)
        self.assertEqual(c_down, 6)
        # wiki log prints local outage notice when Notion is down
        ent_f = self.home / "down_ent.md"
        ent_f.write_text("## 2026-12-28 — Test\n- item\n", encoding="utf-8")
        with mock.patch.object(self.fake, "request", side_effect=all_down):
            c_ld, _, e_ld = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(ent_f)], env=self.env)
        self.assertEqual(c_ld, 1)
        self.assertIn("Wiki tidy failed for:", e_ld)
        # Now Notion is back: --failed retries ALL wikis and clears "all wikis"
        self.fake.children[self.ids["alpha_log"]] = []
        c_rec, o_rec, _ = run_cli(self.fake, ["wiki", "tidy", "--failed"], env=self.env)
        self.assertEqual(c_rec, 0, o_rec)
        self.assertIn("Alpha Wiki", o_rec)
        self.assertNotIn("No failed wikis", o_rec)
        st_after = json.loads((self.home / ".config/notion-cli/tidy-state.json").read_text(encoding="utf-8"))
        self.assertEqual(st_after["failed"], {})

        # 8. Repair 4 on oldest-first Sessions keeps 10 NEWEST by date, moves oldest
        self.fake.children[self.ids["alpha_index"]] = [
            make_block("33000000000000000000000000000400", "heading_2", "Sessions"),
        ]
        # Append 12 sessions in OLDEST-FIRST order (days 01..12)
        for day in range(1, 13):
            self.fake._register_block(
                self.ids["alpha_index"],
                make_block(f"33000000000000000000000000040{day:03d}", "bulleted_list_item", f"2026-12-{day:02d} — Session day {day}"),
            )
        c_s4, o_s4, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c_s4, 0, o_s4)
        idx_now = "\n".join(nc.render_blocks([b for b in self.fake.children[self.ids["alpha_index"]] if not b.get("archived")]))
        self.assertIn("2026-12-12", idx_now)
        self.assertIn("2026-12-03", idx_now)
        self.assertNotIn("2026-12-01", idx_now)
        self.assertNotIn("2026-12-02", idx_now)

        # 9. Trashed archive page during --failed resume refuses to delete live blocks
        trashed_arc = self.fake.add_page("33000000000000000000000000000500", "Log Archive — Trashed", archived=True, blocks=[
            make_block("33000000000000000000000000000501", "heading_2", "2026-12-01 — Old"),
        ])
        with mock.patch.object(nc, "api_request", side_effect=self.fake.request):
            with self.assertRaises(nc.TidyVerifyError):
                nc._resume_verified_archive_trim({"log_id": self.ids["alpha_log"]}, nc.DEFAULT_WIKI_RULES, trashed_arc)

        # 10. per-day log accepts exact same heading `## 2026-12-28` with new bullets
        d_land = self.fake.add_page("33000000000000000000000000000601", "PerDay Same", blocks=[
            make_block("33000000000000000000000000000610", "heading_2", "Local conventions"),
            make_block("33000000000000000000000000000611", "code", "wiki-rules: 1\nlog_day: per-day\n"),
        ])
        d_log = self.fake.add_page("33000000000000000000000000000603", "Log", parent_id=d_land, blocks=[
            make_block("33000000000000000000000000000620", "heading_2", "2026-12-28"),
            make_block("33000000000000000000000000000621", "bulleted_list_item", "First"),
        ])
        self._write_config({
            "registry": self.ids["registry"],
            "extra": [{"name": "PerDay Same", "index": d_land, "log": d_log, "schema": d_land}],
            "approvers": [],
        })
        pd_f = self.home / "pd.md"
        pd_f.write_text("## 2026-12-28\n- Second\n", encoding="utf-8")
        c_pd, o_pd, e_pd = run_cli(self.fake, ["wiki", "log", "PerDay Same", "--file", str(pd_f)], env=self.env)
        self.assertEqual(c_pd, 0, o_pd + e_pd)

        # 11. wiki health --all persists last_full_check
        c_h, _, _ = run_cli(self.fake, ["wiki", "health", "--all", "--json"], env=self.env)
        self.assertEqual(c_h, 0)
        st_h = json.loads((self.home / ".config/notion-cli/tidy-state.json").read_text(encoding="utf-8"))
        self.assertTrue(st_h.get("last_full_check"))

    def test_session_archive_idempotent_with_sessions_folder_and_live_db_link(self):
        # Create a real Sessions folder with 13 child pages, all linked in Index
        sess_folder = self.fake.add_page("34000000000000000000000000000001", "Sessions", parent_id=self.ids["alpha_land"])
        self.fake._register_block(self.ids["alpha_land"], make_block(sess_folder, "child_page", "Sessions"))
        self.fake._register_block(self.ids["alpha_index"], make_block("34000000000000000000000000000010", "heading_2", "Sessions"))
        for idx in range(13):
            spid = f"3400000000000000000000000001{idx:04d}"
            stitle = f"2026-12-{28 - idx:02d} — Session {idx}"
            self.fake.add_page(spid, stitle, parent_id=sess_folder, blocks=[
                make_block(f"3400000000000000000000000002{idx:04d}", "paragraph", f"Body for session {idx}."),
            ])
            self.fake._register_block(sess_folder, make_block(spid, "child_page", stitle))
            self.fake._register_block(
                self.ids["alpha_index"],
                make_block(f"3400000000000000000000000003{idx:04d}", "bulleted_list_item", rich_text=[rt(stitle, mention_page=spid)]),
            )
        # Also link a live Notion database from Index
        db_id = "34000000000000000000000000009999"
        self.fake.databases[db_id] = {"object": "database", "id": db_id, "archived": False}
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block("34000000000000000000000000009998", "bulleted_list_item", rich_text=[rt("Tasks DB", mention_page=db_id)]),
        )

        # Pass 1 moves 3 oldest sessions to Session archive
        c1, o1, e1 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 0, o1 + e1)
        self.assertIn("moved 3 older session line(s)", o1)

        # Pass 2 MUST be 100% clean (0 missing pages, 0 mutations, 0 duplicates in Session archive)
        self.fake.calls.clear()
        c2, o2, e2 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c2, 0, o2 + e2)
        self.assertIn("[CLEAN]", o2)
        self.assertEqual([m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")], [])

        # Health must report 0 missing_index_line and 0 broken_index_link (live DB allowed!)
        ch, oh, eh = run_cli(self.fake, ["wiki", "health", "Alpha Wiki", "--json"], env=self.env)
        self.assertEqual(ch, 0, oh + eh)
        rep = json.loads(oh)["wikis"][0]
        kinds = [i["kind"] for i in rep["issues"]]
        self.assertNotIn("missing_index_line", kinds)
        self.assertNotIn("broken_index_link", kinds)

    def test_wiki_tidy_all_one_fails_others_succeed_exit_6_and_inline_untouched(self):
        # Alpha Wiki fails on GET children; alpha Wiki and Inline Co succeed
        self.fake.fail_rules[("GET", f"/blocks/{self.ids['alpha_log']}/children")] = [502, 502]
        with mock.patch.object(nc, "TIDY_RETRY_WAIT_SECONDS", 0):
            code, out, err = run_cli(self.fake, ["wiki", "tidy", "--all"], env=self.env)
        self.assertEqual(code, 6)
        combined = out + err
        self.assertIn("Wiki tidy failed for: Alpha Wiki.", combined)
        self.assertIn("Reason:", combined)
        self.assertIn("State: The live page did not change.", combined)
        self.assertIn("Run it again: notion-cli wiki tidy --failed", combined)
        # alpha Wiki got last_tidy written (other wikis finished!)
        self.assertIn("alpha Wiki", combined)
        # Legacy Fleet skipped, retired log never touched
        self.assertEqual([p for _, p, _ in self.fake.calls if self.ids["retired_log"] in p], [])

    def test_notion_down_records_local_failure_and_next_command_prints_it(self):
        def all_down(method, path, body=None, **kw):
            raise nc.NotionAPIError(None, method, path, "connection refused", is_network=True)

        with mock.patch.object(nc, "TIDY_RETRY_WAIT_SECONDS", 0):
            with mock.patch.object(self.fake, "request", side_effect=all_down):
                c1, o1, e1 = run_cli(self.fake, ["wiki", "tidy", "--all"], env=self.env)
        self.assertEqual(c1, 6)
        self.assertIn("Wiki tidy failed for:", o1 + e1)
        state_file = self.home / ".config/notion-cli/tidy-state.json"
        self.assertTrue(state_file.is_file())

        # Next command prints failure even when Notion is back or still down
        c2, o2, e2 = run_cli(self.fake, ["wiki", "list"], env=self.env)
        self.assertEqual(c2, 0)
        self.assertIn("Wiki tidy failed for:", o2 + e2)

    def test_maintenance_due_reminder_in_orient_and_log(self):
        self.fake.blocks["20000000000000000000000000000043"]["code"]["rich_text"] = [
            rt("wiki-rules: 1\nlog_order: newest-first\nlast_tidy: 2026-11-01T00:00:00Z\n")
        ]
        c_o, o_o, _ = run_cli(self.fake, ["wiki", "orient", "Alpha Wiki"], env=self.env)
        self.assertEqual(c_o, 0)
        self.assertIn("maintenance due:", o_o)

        entry = self.home / "rem.md"
        entry.write_text("## 2026-12-28 — Check reminder\n- Done.\n", encoding="utf-8")
        c_l, o_l, _ = run_cli(self.fake, ["wiki", "log", "Alpha Wiki", "--file", str(entry)], env=self.env)
        self.assertEqual(c_l, 0)
        self.assertIn("maintenance due:", o_l)

    def test_wiki_compare_finds_missing_facts(self):
        old_f = self.home / "old.md"
        new_f = self.home / "new.md"
        old_f.write_text(
            "Merged commit a1b2c3d in PR #42 on 2026-11-15 costing $1,250.00 (0.75% fee) see https://example.com/spec\n",
            encoding="utf-8",
        )
        new_f.write_text(
            "Merged commit a1b2c3d on 2026-11-15 costing $1,250.00\n",
            encoding="utf-8",
        )
        c1, o1, _ = run_cli(self.fake, ["wiki", "compare", str(old_f), str(new_f), "--json"], env=self.env)
        self.assertEqual(c1, 1)
        diff = json.loads(o1)
        self.assertEqual(diff["shas"], [])
        self.assertIn("#42", diff["prs"])
        self.assertIn("0.75%", diff["amounts"])
        self.assertIn("https://example.com/spec", diff["urls"])

        c2, o2, _ = run_cli(self.fake, ["wiki", "compare", str(old_f), str(old_f), "--json"], env=self.env)
        self.assertEqual(c2, 0)
        self.assertEqual(json.loads(o2)["missing_count"], 0)

    def test_wiki_proposals_checks_approver_id(self):
        maint_id = self.fake.add_page("10000000000000000000000000000099", "Maintenance", parent_id=self.ids["home"], blocks=[
            make_block(
                "10000000000000000000000000009901",
                "to_do",
                "Archive Plan v1.6",
                extra={"checked": True},
                last_edited_by="11111111111111111111111111111188",  # approver!
            ),
            make_block(
                "10000000000000000000000000009902",
                "to_do",
                "Unauthorized merge",
                extra={"checked": True},
                last_edited_by="22222222222222222222222222222277",  # NOT in approvers!
            ),
            make_block(
                "10000000000000000000000000009903",
                "to_do",
                "Unchecked item",
                extra={"checked": False},
                last_edited_by="11111111111111111111111111111188",
            ),
        ])
        self.fake._register_block(self.ids["home"], make_block(maint_id, "child_page", "Maintenance"))

        c_all, o_all, _ = run_cli(self.fake, ["wiki", "proposals", "--json"], env=self.env)
        self.assertEqual(c_all, 0, o_all)
        all_p = json.loads(o_all)
        self.assertEqual(len(all_p), 3)
        self.assertTrue(all_p[0]["approved"])
        self.assertFalse(all_p[1]["approved"])
        self.assertFalse(all_p[2]["approved"])

        c_app, o_app, _ = run_cli(self.fake, ["wiki", "proposals", "--approved", "--json"], env=self.env)
        self.assertEqual(c_app, 0)
        app_p = json.loads(o_app)
        self.assertEqual(len(app_p), 1)
        self.assertEqual(app_p[0]["text"], "Archive Plan v1.6")

    def test_cross_machine_failed_resume_and_retry_wait_and_expired_lock(self):
        # 1. Expired lock (>2h old) does not block tidy
        self.fake.blocks["20000000000000000000000000000043"]["code"]["rich_text"] = [
            rt("wiki-rules: 1\nlog_order: newest-first\ntidy_lock: 2026-01-01T00:00:00Z stalehost\n")
        ]
        self._populate_same_month_over_budget_log(self.ids["alpha_log"], entry_count=12, chars_per_entry=3200)
        orig_req = self.fake.request
        del_count = {"n": 0}

        def crash_mid_delete(method, path, body=None, **kw):
            if method == "DELETE":
                del_count["n"] += 1
                if del_count["n"] >= 3:
                    raise nc.NotionAPIError(429, method, path, "rate limited")
            return orig_req(method, path, body, **kw)

        sleep_calls = []
        with mock.patch.object(nc.time, "sleep", side_effect=lambda s: sleep_calls.append(s)):
            with mock.patch.object(self.fake, "request", side_effect=crash_mid_delete):
                c1, _, _ = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 6)
        self.assertIn(60, sleep_calls, "Expected a 60s retry wait on HTTP 429")

        # 2. Simulate running --failed on ANOTHER machine (no local tidy-state.json!)
        state_path = self.home / ".config/notion-cli/tidy-state.json"
        state_path.unlink()
        c2, o2, _ = run_cli(self.fake, ["wiki", "tidy", "--failed"], env=self.env)
        self.assertEqual(c2, 0, o2)
        live_log = [b for b in self.fake.children[self.ids["alpha_log"]] if not b.get("archived")]
        arc_pages = [p for p in self.fake.pages.values() if nc.extract_title(p).startswith("Log Archive — 2026-12") and not p["archived"]]
        self.assertEqual(len(arc_pages), 1)
        titles = [e["heading_text"] for e in nc.segment_log_blocks(live_log, nc.DEFAULT_WIKI_RULES)["entries"]]
        titles.extend(
            e["heading_text"]
            for e in nc.segment_log_blocks([b for b in self.fake.children[arc_pages[0]["id"]] if not b.get("archived")], nc.DEFAULT_WIKI_RULES)["entries"]
        )
        self.assertEqual(len(titles), 12)
        self.assertEqual(len(set(titles)), 12)

    def test_wiki_tidy_links_existing_plain_text_in_index_and_table_cells(self):
        # Create 4 child pages not yet linked in Alpha Wiki Index:
        # 1) "Vault Recovery" appears as plain text in a table cell
        # 2) "Fee Router" appears as plain text in a bulleted_list_item
        # 3) "Auth" must NOT falsely match substring inside "Authentication"
        # 4) "Brand New Page" is not mentioned in Index at all
        vault_id = self.fake.add_page(
            "35000000000000000000000000000001",
            "Vault Recovery",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("35000000000000000000000000000101", "paragraph", "Seedless vault recovery details.")],
        )
        router_id = self.fake.add_page(
            "35000000000000000000000000000002",
            "Fee Router",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("35000000000000000000000000000102", "paragraph", "Routes swap fees cleanly.")],
        )
        auth_id = self.fake.add_page(
            "35000000000000000000000000000003",
            "Auth",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("35000000000000000000000000000103", "paragraph", "Auth module.")],
        )
        brand_new_id = self.fake.add_page(
            "35000000000000000000000000000004",
            "Brand New Page",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("35000000000000000000000000000104", "paragraph", "Brand new summary.")],
        )
        for pid, title in [
            (vault_id, "Vault Recovery"),
            (router_id, "Fee Router"),
            (auth_id, "Auth"),
            (brand_new_id, "Brand New Page"),
        ]:
            self.fake._register_block(self.ids["alpha_land"], make_block(pid, "child_page", title))

        # Populate Index (keeping existing linked Widget API) with a plain-text table row, plain-text bullet, and decoy
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block("35000000000000000000000000000201", "heading_2", "Pages"),
        )
        tbl_id = self.fake.add_table(
            self.ids["alpha_index"],
            "35000000000000000000000000000300",
            [
                ["Page", "Summary", "Status"],
                ["Vault Recovery", "Seedless recovery model", "Current"],
            ],
        )
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block("35000000000000000000000000000202", "bulleted_list_item", "Fee Router — handles 0.75% swap routing"),
        )
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block("35000000000000000000000000000203", "bulleted_list_item", "Authentication notes only"),
        )
        initial_top_count = len(self.fake.children[self.ids["alpha_index"]])

        # Dry-run should report linking 2 existing plain-text entries and adding 2 missing lines without writing
        self.fake.calls.clear()
        cd, od, ed = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki", "--dry-run"], env=self.env)
        self.assertEqual(cd, 0, od + ed)
        self.assertIn("would link 2", od)
        self.assertIn("would add 2", od)
        self.assertEqual([m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")], [])

        # Live tidy links the 2 plain-text entries in place and appends ONLY the 2 genuinely missing pages
        c1, o1, e1 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 0, o1 + e1)
        self.assertIn("linked 2", o1)
        self.assertIn("added 2", o1)

        # Top-level Index block count grew by ONLY 2 (Auth + Brand New Page), NOT 4!
        top_blocks = [b for b in self.fake.children[self.ids["alpha_index"]] if not b.get("archived")]
        self.assertEqual(len(top_blocks), initial_top_count + 2)

        # Table data row cell 0 now carries a page mention to vault_id; other cells preserved verbatim
        tbl_rows = [b for b in self.fake.children[tbl_id] if not b.get("archived")]
        data_cells = tbl_rows[1]["table_row"]["cells"]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([tbl_rows[1]]), [vault_id])
        self.assertEqual(nc.rich_text_to_str(data_cells[1]), "Seedless recovery model")
        self.assertEqual(nc.rich_text_to_str(data_cells[2]), "Current")

        # Bullet block 202 now links router_id while keeping trailing summary text verbatim
        router_blk = self.fake.blocks["35000000000000000000000000000202"]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([router_blk]), [router_id])
        self.assertIn("handles 0.75% swap routing", nc._block_plain_text(router_blk))

        # Decoy bullet "Authentication notes only" was NOT linked to auth_id
        decoy_blk = self.fake.blocks["35000000000000000000000000000203"]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([decoy_blk]), [])

        # Pass 2 is completely CLEAN with zero mutations
        self.fake.calls.clear()
        c2, o2, e2 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c2, 0, o2 + e2)
        self.assertIn("[CLEAN]", o2)
        self.assertEqual([m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")], [])

        # Health reports zero missing_index_line
        ch, oh, eh = run_cli(self.fake, ["wiki", "health", "Alpha Wiki", "--json"], env=self.env)
        self.assertEqual(ch, 0, oh + eh)
        kinds = [i["kind"] for i in json.loads(oh)["wikis"][0]["issues"]]
        self.assertNotIn("missing_index_line", kinds)

    def test_wiki_tidy_plain_text_edge_cases_timestamps_toggle_heading_prefix_and_empty_cells(self):
        # 1. Shorter prefix title ("Vault") registered BEFORE longer title ("Vault Recovery"),
        #    plus two pages in the same table row with an empty cell [], plus a page inside a toggleable heading,
        #    plus 12 plain-text session pages so Repair 3 PATCHes a session bullet before Repair 4 deletes it!
        vault_short = self.fake.add_page("37000000000000000000000000000001", "Vault", parent_id=self.ids["alpha_land"])
        vault_long = self.fake.add_page("37000000000000000000000000000002", "Vault Recovery", parent_id=self.ids["alpha_land"])
        toggle_pg = self.fake.add_page("37000000000000000000000000000003", "Hidden Runbook", parent_id=self.ids["alpha_land"])
        self.fake._register_block(self.ids["alpha_land"], make_block(vault_short, "child_page", "Vault"))
        self.fake._register_block(self.ids["alpha_land"], make_block(vault_long, "child_page", "Vault Recovery"))
        self.fake._register_block(self.ids["alpha_land"], make_block(toggle_pg, "child_page", "Hidden Runbook"))

        tbl_id = self.fake.add_table(
            self.ids["alpha_index"],
            "37000000000000000000000000000100",
            [
                ["Primary", "Related", "Notes"],
                [[rt("Vault Recovery")], [rt("Vault")], []],
            ],
        )
        # Toggleable heading containing plain-text Hidden Runbook
        tog_hdr = make_block(
            "37000000000000000000000000000200",
            "heading_2",
            "Runbooks",
            extra={"is_toggleable": True, "children": [
                make_block("37000000000000000000000000000201", "bulleted_list_item", "Hidden Runbook — deploy steps"),
            ]},
        )
        self.fake._register_block(self.ids["alpha_index"], tog_hdr)

        # 12 plain-text session child pages under Sessions (Repair 3 links, then Repair 4 must delete 2 oldest cleanly!)
        sess_folder = self.fake.add_page("37000000000000000000000000000300", "Sessions", parent_id=self.ids["alpha_land"])
        self.fake._register_block(self.ids["alpha_land"], make_block(sess_folder, "child_page", "Sessions"))
        self.fake._register_block(self.ids["alpha_index"], make_block("37000000000000000000000000000310", "heading_2", "Sessions"))
        for idx in range(12):
            spid = f"3700000000000000000000000001{idx:04d}"
            stitle = f"2026-12-{28 - idx:02d} — Session {idx}"
            self.fake.add_page(spid, stitle, parent_id=sess_folder)
            self.fake._register_block(sess_folder, make_block(spid, "child_page", stitle))
            self.fake._register_block(
                self.ids["alpha_index"],
                make_block(f"3700000000000000000000000002{idx:04d}", "bulleted_list_item", stitle),
            )

        c1, o1, e1 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 0, o1 + e1)
        self.assertIn("linked 15", o1)
        self.assertIn("moved 2 older session line(s)", o1)

        # Both cells in same table row linked to their exact pages; empty cell stayed []
        row1 = [b for b in self.fake.children[tbl_id] if not b.get("archived")][1]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([row1]), [vault_long, vault_short])
        self.assertEqual(row1["table_row"]["cells"][2], [])

        # Pass 2 MUST be [CLEAN] with zero writes (proving updated last_edited_time let Repair 4 delete!)
        self.fake.calls.clear()
        c2, o2, e2 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c2, 0, o2 + e2)
        self.assertIn("[CLEAN]", o2)
        self.assertEqual([m for m, _, _ in self.fake.calls if m in ("POST", "PATCH", "DELETE")], [])

        # wiki health sees toggleable heading link -> zero missing_index_line
        ch, oh, eh = run_cli(self.fake, ["wiki", "health", "Alpha Wiki", "--full", "--json"], env=self.env)
        self.assertEqual(ch, 0, oh + eh)
        kinds = [i["kind"] for i in json.loads(oh)["wikis"][0]["issues"]]
        self.assertNotIn("missing_index_line", kinds)

    def test_wiki_tidy_rereads_block_before_patch_preserves_concurrent_edit_and_falls_back_when_removed(self):
        router_id = self.fake.add_page(
            "38000000000000000000000000000001",
            "Fee Router",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("38000000000000000000000000000101", "paragraph", "Routes swap fees.")],
        )
        vault_id = self.fake.add_page(
            "38000000000000000000000000000002",
            "Vault Recovery",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("38000000000000000000000000000102", "paragraph", "Vault recovery spec.")],
        )
        ghost_id = self.fake.add_page(
            "38000000000000000000000000000003",
            "Ghost Page",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("38000000000000000000000000000103", "paragraph", "Ghost page summary.")],
        )
        for pid, title in [(router_id, "Fee Router"), (vault_id, "Vault Recovery"), (ghost_id, "Ghost Page")]:
            self.fake._register_block(self.ids["alpha_land"], make_block(pid, "child_page", title))

        router_blk_id = "38000000000000000000000000000201"
        ghost_blk_id = "38000000000000000000000000000202"
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block(router_blk_id, "bulleted_list_item", "Fee Router — old summary"),
        )
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block(ghost_blk_id, "bulleted_list_item", "Ghost Page — old summary"),
        )
        tbl_id = self.fake.add_table(
            self.ids["alpha_index"],
            "38000000000000000000000000000300",
            [
                ["Page", "Summary"],
                ["Vault Recovery", "old table note"],
            ],
        )
        row_blk_id = self.fake.children[tbl_id][1]["id"]

        # Simulate another agent editing all three blocks AFTER idx_blocks is read (when tidy_lock is acquired)
        orig_req = self.fake.request
        injected = {"done": False}

        def concurrent_edit_req(method, path, body=None, **kw):
            res = orig_req(method, path, body, **kw)
            if not injected["done"] and method == "PATCH" and isinstance(body, dict) and "code" in body:
                injected["done"] = True
                # 1. Other agent edits trailing text on Fee Router bullet
                self.fake.blocks[router_blk_id]["bulleted_list_item"]["rich_text"] = [
                    rt("Fee Router — updated by other agent (PR #99)")
                ]
                self.fake.blocks[router_blk_id]["last_edited_time"] = "2026-12-28T11:11:11.000Z"
                # 2. Other agent edits sibling cell on Vault Recovery table row
                self.fake.blocks[row_blk_id]["table_row"]["cells"][1] = [rt("table edited by other agent")]
                self.fake.blocks[row_blk_id]["last_edited_time"] = "2026-12-28T11:11:12.000Z"
                # 3. Other agent removes Ghost Page title from its bullet completely
                self.fake.blocks[ghost_blk_id]["bulleted_list_item"]["rich_text"] = [
                    rt("Unrelated Topic — replaced by other agent")
                ]
                self.fake.blocks[ghost_blk_id]["last_edited_time"] = "2026-12-28T11:11:13.000Z"
            return res

        with mock.patch.object(self.fake, "request", side_effect=concurrent_edit_req):
            c1, o1, e1 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 0, o1 + e1)

        # Fee Router bullet links router_id AND keeps the concurrent edit
        router_blk = self.fake.blocks[router_blk_id]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([router_blk]), [router_id])
        self.assertIn("updated by other agent (PR #99)", nc._block_plain_text(router_blk))

        # Vault Recovery row links vault_id AND keeps the other agent's sibling cell edit
        row_blk = self.fake.blocks[row_blk_id]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([row_blk]), [vault_id])
        self.assertEqual(nc.rich_text_to_str(row_blk["table_row"]["cells"][1]), "table edited by other agent")

        # Ghost Page bullet stays untouched (no link added), and Ghost Page gets a new Index line
        ghost_blk = self.fake.blocks[ghost_blk_id]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([ghost_blk]), [])
        self.assertEqual(nc._block_plain_text(ghost_blk), "Unrelated Topic — replaced by other agent")
        all_idx_ids = nc._extract_all_page_ids_from_blocks(
            [b for b in self.fake.children[self.ids["alpha_index"]] if not b.get("archived")]
        )
        self.assertIn(ghost_id, all_idx_ids)

    def test_wiki_tidy_only_links_exact_cell_or_entry_start_never_mid_sentence_or_linked_entry(self):
        adr4_id = self.fake.add_page("39000000000000000000000000000001", "ADR-004 — Protections", parent_id=self.ids["alpha_land"])
        build_id = self.fake.add_page(
            "39000000000000000000000000000002",
            "Build",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("39000000000000000000000000000102", "paragraph", "Build system reference.")],
        )
        vault_id = self.fake.add_page(
            "39000000000000000000000000000003",
            "Vault",
            parent_id=self.ids["alpha_land"],
            blocks=[make_block("39000000000000000000000000000103", "paragraph", "Vault architecture.")],
        )
        colon_id = self.fake.add_page("39000000000000000000000000000004", "Deploy", parent_id=self.ids["alpha_land"])
        exact_a_id = self.fake.add_page("39000000000000000000000000000005", "Alpha Spec", parent_id=self.ids["alpha_land"])
        exact_b_id = self.fake.add_page("39000000000000000000000000000006", "Beta Spec", parent_id=self.ids["alpha_land"])

        for pid, title in [
            (adr4_id, "ADR-004 — Protections"),
            (build_id, "Build"),
            (vault_id, "Vault"),
            (colon_id, "Deploy"),
            (exact_a_id, "Alpha Spec"),
            (exact_b_id, "Beta Spec"),
        ]:
            self.fake._register_block(self.ids["alpha_land"], make_block(pid, "child_page", title))

        # Mid-sentence paragraph ("build"), non-separator bullet ("Build a ..."), and already-linked ADR-004 line & row
        p_build_id = "39000000000000000000000000000201"
        b_build_id = "39000000000000000000000000000202"
        b_adr4_id = "39000000000000000000000000000203"
        p_colon_id = "39000000000000000000000000000204"
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block(p_build_id, "paragraph", "Read this before you build or deploy"),
        )
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block(b_build_id, "bulleted_list_item", "Build a new worker pipeline"),
        )
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block(
                b_adr4_id,
                "bulleted_list_item",
                rich_text=[rt("ADR-004 — Protections", mention_page=adr4_id), rt(" — vault fee and clawback scope")],
            ),
        )
        # Valid entry-start paragraph with ":" separator
        self.fake._register_block(
            self.ids["alpha_index"],
            make_block(p_colon_id, "paragraph", "Deploy: step-by-step release guide"),
        )
        # Table with (1) already-linked ADR-004 row whose sibling cell is "Vault", (2) partial cell text, and (3) two exact plain-text titles in one row
        tbl_id = self.fake.add_table(
            self.ids["alpha_index"],
            "39000000000000000000000000000300",
            [
                ["Col A", "Col B", "Notes"],
                [[rt("ADR-004 — Protections", mention_page=adr4_id)], [rt("Vault")], [rt("Existing linked entry")]],
                [[rt("Notes on Build")], [rt("Overview of Vault")], [rt("Not exact full cell")]],
                [[rt("Alpha Spec")], [rt("Beta Spec")], [rt("Two exact titles in one row")]],
            ],
        )
        initial_top_count = len(self.fake.children[self.ids["alpha_index"]])

        c1, o1, e1 = run_cli(self.fake, ["wiki", "tidy", "Alpha Wiki"], env=self.env)
        self.assertEqual(c1, 0, o1 + e1)
        self.assertIn("linked 3", o1)  # Deploy + Alpha Spec + Beta Spec
        self.assertIn("added 2", o1)   # Build + Vault

        # Mid-sentence paragraph, non-separator bullet, and linked ADR-004 line must be UNCHANGED
        self.assertEqual(nc._extract_all_page_ids_from_blocks([self.fake.blocks[p_build_id]]), [])
        self.assertEqual(nc._block_plain_text(self.fake.blocks[p_build_id]), "Read this before you build or deploy")
        self.assertEqual(nc._extract_all_page_ids_from_blocks([self.fake.blocks[b_build_id]]), [])
        self.assertEqual(nc._block_plain_text(self.fake.blocks[b_build_id]), "Build a new worker pipeline")
        self.assertEqual(nc._extract_all_page_ids_from_blocks([self.fake.blocks[b_adr4_id]]), [adr4_id])
        self.assertIn("vault fee and clawback scope", nc._block_plain_text(self.fake.blocks[b_adr4_id]))

        # Table rows 1 and 2 must be UNCHANGED; row 3 must have BOTH exact titles linked
        rows = [b for b in self.fake.children[tbl_id] if not b.get("archived")]
        self.assertEqual(nc._extract_all_page_ids_from_blocks([rows[1]]), [adr4_id])
        self.assertEqual(nc.rich_text_to_str(rows[1]["table_row"]["cells"][1]), "Vault")
        self.assertEqual(nc._extract_all_page_ids_from_blocks([rows[2]]), [])
        self.assertEqual(nc._extract_all_page_ids_from_blocks([rows[3]]), [exact_a_id, exact_b_id])

        # Entry-start paragraph with ":" linked Deploy
        self.assertEqual(nc._extract_all_page_ids_from_blocks([self.fake.blocks[p_colon_id]]), [colon_id])

        # Build and Vault each received their own new Index line
        top_blocks = [b for b in self.fake.children[self.ids["alpha_index"]] if not b.get("archived")]
        self.assertEqual(len(top_blocks), initial_top_count + 2)
        all_top_ids = nc._extract_all_page_ids_from_blocks(top_blocks)
        self.assertIn(build_id, all_top_ids)
        self.assertIn(vault_id, all_top_ids)

    def test_wiki_health_60_day_rule_exempts_session_decision_plan_archive_keeps_concept_component_runbook(self):
        old_ts = "2026-08-01T10:00:00.000Z"  # >140 days before 2026-12-28
        self.fake.children[self.ids["alpha_index"]] = []

        # Pages that MUST still trigger current_page_stale (>60 days)
        keep_specs = [
            ("36000000000000000000000000000001", "Core Concept", "*Type: Concept · Maintainer: Leo · Status: Current*", "Concepts"),
            ("36000000000000000000000000000002", "Scanner Service", "*Type: Component · Maintainer: Leo · Status: Current*", "Components"),
            ("36000000000000000000000000000003", "Deploy Procedure", "*Type: Runbook · Maintainer: Leo · Status: Current*", "Runbooks"),
            ("36000000000000000000000000000004", "Archive Pipeline", "*Type: Component · Status: Current*", "Components"),
            ("36000000000000000000000000000005", "Session Manager", "*Type: Component — Session Manager · Status: Current*", "Components"),
            ("36000000000000000000000000000006", "Disaster Recovery Plan", "*Status: Current*", "Runbooks"),
            ("36000000000000000000000000000007", "Token Auth", "*Status: Current*\nSupported token type: session cookie", "Components"),
        ]
        # Pages that MUST be exempt from the 60-day rule
        exempt_specs = [
            ("36000000000000000000000000000011", "2026-08-01 — Launch Session", "*Type: Session · Maintainer: Leo · Status: Current*", "Sessions"),
            ("36000000000000000000000000000012", "ADR-001 — Fee model", "*Type: Decision · Maintainer: Leo · Status: Current*", "Decisions"),
            ("36000000000000000000000000000013", "Migration Plan v1", "*Type: Plan · Maintainer: Leo · Status: Current*", "Plans"),
            ("36000000000000000000000000000014", "Legacy Notes Snapshot", "*Type: Archive · Maintainer: Leo · Status: Current*", "Archive"),
            ("36000000000000000000000000000015", "ADR-002 — Untyped Decision", "*Status: Current*", "Decisions"),
            ("36000000000000000000000000000016", "Q3 Rollout Plan", "*Status: Current*", "Overview"),
            ("36000000000000000000000000000017", "2026-07-15 — Untyped Retro", "*Status: Current*", "Sessions"),
            ("36000000000000000000000000000018", "Old Notes Archive", "*Status: Current*", "Overview"),
        ]

        by_sec: dict[str, list[tuple[str, str]]] = {}
        for pid, title, hdr, sec in keep_specs + exempt_specs:
            self.fake.add_page(
                pid,
                title,
                parent_id=self.ids["alpha_land"],
                last_edited_time=old_ts,
                blocks=[make_block(f"3601{pid[4:]}", "paragraph", hdr)],
            )
            by_sec.setdefault(sec, []).append((pid, title))

        seq = 1
        for sec, items in by_sec.items():
            self.fake._register_block(
                self.ids["alpha_index"],
                make_block(f"3602000000000000000000000000{seq:04d}", "heading_2", sec),
            )
            seq += 1
            for pid, title in items:
                self.fake._register_block(
                    self.ids["alpha_index"],
                    make_block(
                        f"3602000000000000000000000000{seq:04d}",
                        "bulleted_list_item",
                        rich_text=[rt(title, mention_page=pid)],
                    ),
                )
                seq += 1

        ch, oh, eh = run_cli(self.fake, ["wiki", "health", "Alpha Wiki", "--full", "--json"], env=self.env)
        self.assertEqual(ch, 0, oh + eh)
        rep = json.loads(oh)["wikis"][0]
        stale_ids = {i["page_id"] for i in rep["issues"] if i["kind"] == "current_page_stale"}
        expected_ids = {spec[0] for spec in keep_specs}
        self.assertEqual(stale_ids, expected_ids)


class TestStep3WikiSkillAndInstaller(unittest.TestCase):
    def setUp(self):
        self.repo_root = Path(__file__).resolve().parents[1]
        self.skill_dir = self.repo_root / "skills" / "wiki"

    def test_skill_files_size_limits_description_and_hygiene(self):
        limits = {
            self.skill_dir / "SKILL.md": 6000,
            self.skill_dir / "references" / "ingest.md": 5000,
            self.skill_dir / "references" / "create.md": 5000,
            self.skill_dir / "references" / "maintain.md": 5000,
        }
        hex32_re = re.compile(r"\b[0-9a-fA-F]{32}\b|\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
        for path, cap in limits.items():
            self.assertTrue(path.is_file(), f"Missing skill file: {path}")
            text = path.read_text(encoding="utf-8")
            self.assertLessEqual(len(text), cap, f"{path.name} is {len(text)} chars (limit {cap})")
            self.assertNotIn("/Users/", text, f"Absolute macOS user path forbidden in {path}")
            self.assertIsNone(hex32_re.search(text), f"32-hex page ID forbidden in {path}")

        skill_md = (self.skill_dir / "SKILL.md").read_text(encoding="utf-8")
        m_desc = re.search(r"^description:\s*(.+)$", skill_md, re.MULTILINE)
        self.assertIsNotNone(m_desc)
        desc = m_desc.group(1).strip()
        self.assertEqual(desc, "Use to read, update or create a Notion wiki.")
        self.assertLessEqual(len(desc), 60)

    def test_install_sh_skills_dir_option_and_default_behavior(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            bin_dest = Path(td) / "bin"
            skills_dest = Path(td) / "skills"

            # Without --skills-dir: installs only bin/*, does not create skills_dest
            res1 = subprocess.run(
                [str(self.repo_root / "install.sh"), "--dest", str(bin_dest)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue((bin_dest / "notion-cli").is_file())
            self.assertFalse(skills_dest.exists())
            self.assertIn("Installed notion-cli", res1.stdout)

            # With --skills-dir: installs bin/* and copies skills/wiki
            res2 = subprocess.run(
                [str(self.repo_root / "install.sh"), "--dest", str(bin_dest), "--skills-dir", str(skills_dest)],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue((skills_dest / "wiki" / "SKILL.md").is_file())
            self.assertTrue((skills_dest / "wiki" / "references" / "ingest.md").is_file())
            self.assertTrue((skills_dest / "wiki" / "references" / "create.md").is_file())
            self.assertTrue((skills_dest / "wiki" / "references" / "maintain.md").is_file())
            self.assertIn("Installed skill wiki", res2.stdout)


if __name__ == "__main__":
    unittest.main()
