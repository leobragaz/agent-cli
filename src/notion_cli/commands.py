"""Base Notion CLI subcommands."""

from __future__ import annotations

from pathlib import Path
import json
import sys

from notion_cli import api
from notion_cli import markdown
from notion_cli import props as props_mod

def cmd_auth_check(args):
    _, source = api.resolve_token_with_source()
    me = api.api_request("GET", "/users/me")
    out = {
        "ok": True,
        "token_source": source,
        "bot_id": me.get("id"),
        "bot_name": me.get("name"),
        "type": me.get("type"),
    }
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(f"OK | source={source} | bot={out['bot_name']} ({out['bot_id']})")


def cmd_users(args):
    users = props_mod.fetch_users()
    q = (args.query or "").strip().lower()
    filtered = []
    for u in users:
        name = u.get("name") or ""
        email = (u.get("person") or {}).get("email") or ""
        if q and q not in name.lower() and q not in email.lower():
            continue
        filtered.append(
            {
                "id": u.get("id"),
                "type": u.get("type"),
                "name": name,
                "email": email or None,
            }
        )
    if args.json:
        print(json.dumps(filtered, indent=2, ensure_ascii=False))
        return
    if not filtered:
        print("No matching users.")
        return
    for u in filtered:
        extra = f" <{u['email']}>" if u["email"] else ""
        print(f"[{u['type']}] {u['id']} | {u['name']}{extra}")


def cmd_schema(args):
    did = api.normalize_id(args.db_id)
    db = api.api_request("GET", f"/databases/{did}")
    props = db.get("properties", {})
    if args.json:
        summary = {}
        for name, meta in props.items():
            ptype = meta.get("type")
            entry: dict = {"id": meta.get("id"), "type": ptype}
            if ptype in ("select", "status", "multi_select"):
                opts = (meta.get(ptype) or {}).get("options", [])
                entry["options"] = [o.get("name") for o in opts]
            elif ptype == "relation":
                entry["database_id"] = (meta.get("relation") or {}).get("database_id")
            summary[name] = entry
        print(
            json.dumps(
                {"id": db.get("id"), "title": props_mod.extract_title(db), "properties": summary},
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    print(f"# Database: {props_mod.extract_title(db)} ({db.get('id')})")
    for name, meta in sorted(props.items()):
        ptype = meta.get("type")
        if ptype in ("select", "status", "multi_select"):
            opts = [o.get("name", "") for o in (meta.get(ptype) or {}).get("options", [])]
            print(f"- {name} ({ptype}): {', '.join(opts)}")
        elif ptype == "relation":
            rel_db = (meta.get("relation") or {}).get("database_id", "")
            print(f"- {name} (relation -> {rel_db})")
        else:
            print(f"- {name} ({ptype})")


def cmd_search(args):
    body: dict = {"page_size": min(args.limit, 100)}
    if args.query:
        body["query"] = args.query
    if args.type:
        body["filter"] = {"property": "object", "value": args.type}
    res = api.api_request("POST", "/search", body)
    results = res.get("results", [])[: args.limit]
    if args.json:
        out = [
            {
                "id": item.get("id"),
                "id_hex": api.hex32(item.get("id", "")),
                "object": item.get("object"),
                "title": props_mod.extract_title(item),
                "url": item.get("url"),
                "last_edited_time": item.get("last_edited_time"),
                "parent": item.get("parent"),
            }
            for item in results
        ]
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    if not results:
        print("No results found.")
        return
    for item in results:
        kind = "db" if item.get("object") == "database" else "page"
        title = props_mod.extract_title(item)
        print(f"[{kind}] {item.get('id')} | {title}")


def cmd_read(args):
    pid = api.normalize_id(args.page_id)
    page = api.api_request("GET", f"/pages/{pid}")
    blocks = api.fetch_children(pid)
    section_notice = None
    if getattr(args, "section", None):
        sliced, found = markdown.slice_section_blocks(blocks, args.section)
        if not found:
            print(f"Error: section '{args.section}' not found on page {pid}.", file=sys.stderr)
            sys.exit(1)
        if len(sliced) < len(blocks):
            section_notice = f"[showing section \"{args.section}\" only ({len(sliced)} of {len(blocks)} blocks); run `notion-cli read {pid}` for the full page]"
        blocks = sliced

    rendered = markdown.render_blocks(blocks, show_ids=args.ids, max_depth=args.depth)
    md_text = "\n".join(rendered)
    trunc_notice = None
    max_chars = getattr(args, "max_chars", None)
    if max_chars is not None and max_chars > 0 and len(md_text) > max_chars:
        total_len = len(md_text)
        cut = md_text.rfind("\n", 0, max_chars)
        if cut < max_chars // 2:
            cut = max_chars
        md_text = md_text[:cut].rstrip()
        trunc_notice = f"[truncated: showed {len(md_text)} of {total_len} chars; run `notion-cli read {pid}` for the full page]"

    if args.json:
        out = {
            "id": page.get("id"),
            "id_hex": api.hex32(page.get("id", "")),
            "title": props_mod.extract_title(page),
            "url": page.get("url"),
            "archived": page.get("archived", False),
            "last_edited_time": page.get("last_edited_time"),
            "parent": page.get("parent"),
            "props": props_mod.simplify_props(page.get("properties", {})),
            "markdown": md_text,
        }
        if section_notice:
            out["section"] = args.section
            out["truncated"] = True
            out["notice"] = section_notice
        if trunc_notice:
            out["truncated"] = True
            out["truncation_notice"] = trunc_notice
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return
    print(f"# {props_mod.extract_title(page)}")
    if args.ids:
        print(f"<!-- page_id: {page.get('id')} | last_edited: {page.get('last_edited_time')} -->")
    print()
    if md_text:
        print(md_text)
    if section_notice:
        print(f"\n{section_notice}")
    if trunc_notice:
        print(f"\n{trunc_notice}")


def cmd_page_info(args):
    pid = api.normalize_id(args.page_id)
    page = api.api_request("GET", f"/pages/{pid}")
    if args.json:
        out = {
            "id": page.get("id"),
            "id_hex": api.hex32(page.get("id", "")),
            "title": props_mod.extract_title(page),
            "url": page.get("url"),
            "archived": page.get("archived", False),
            "in_trash": page.get("in_trash", False),
            "last_edited_time": page.get("last_edited_time"),
            "parent": page.get("parent"),
            "props": props_mod.simplify_props(page.get("properties", {})),
            "raw_properties": page.get("properties", {}),
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    print(f"Title: {props_mod.extract_title(page)}")
    print(f"ID: {page.get('id')}")
    print(f"URL: {page.get('url')}")
    print(f"Archived: {page.get('archived', False)}")
    print(f"Last edited: {page.get('last_edited_time')}")
    print(f"Parent: {json.dumps(page.get('parent', {}))}")
    props = page.get("properties", {})
    if props and (args.props or len(props) > 1):
        print("Properties:")
        for k, v in props.items():
            val = props_mod.extract_prop_value(v)
            if val:
                print(f"  {k}: {val}")


def cmd_get_block(args):
    bid = api.normalize_id(args.block_id)
    blk = api.api_request("GET", f"/blocks/{bid}")
    print(json.dumps(blk, indent=2, ensure_ascii=False))


def cmd_update_block(args):
    bid = api.normalize_id(args.block_id)
    if args.json:
        payload = json.loads(args.json)
    else:
        existing = api.api_request("GET", f"/blocks/{bid}")
        btype = existing.get("type")
        if not btype or btype not in existing or "rich_text" not in existing[btype]:
            if btype == "to_do" and args.checked is not None and not (args.text or args.stdin or args.file):
                payload = {"to_do": {"checked": args.checked.lower() == "true"}}
            else:
                print(f"Error: block type '{btype}' does not support --text; use --json instead.", file=sys.stderr)
                sys.exit(1)
        else:
            if args.checked is not None and not (args.text or args.stdin or args.file) and btype == "to_do":
                payload = {"to_do": {"checked": args.checked.lower() == "true"}}
            else:
                text = props_mod._read_text_arg(args).strip()
                payload = {btype: {"rich_text": markdown.md_to_rich_text(text)}}
                if btype == "to_do" and args.checked is not None:
                    payload[btype]["checked"] = args.checked.lower() == "true"
    res = api.api_request("PATCH", f"/blocks/{bid}", payload)
    print(f"Updated block {res.get('id')} ({res.get('type')})")


def cmd_delete_block(args):
    bid = api.normalize_id(args.block_id)
    res = api.api_request("DELETE", f"/blocks/{bid}")
    print(f"Archived block {res.get('id')} ({res.get('type')})")


def cmd_query(args):
    did = api.normalize_id(args.db_id)
    rows: list[dict] = []
    cursor = None
    filter_obj = json.loads(args.filter) if args.filter else None
    sorts_obj = json.loads(args.sorts) if args.sorts else None

    while True:
        page_size = 100 if args.all else min(args.limit - len(rows), 100)
        body: dict = {"page_size": max(page_size, 1)}
        if filter_obj:
            body["filter"] = filter_obj
        if sorts_obj:
            body["sorts"] = sorts_obj
        if cursor:
            body["start_cursor"] = cursor
        res = api.api_request("POST", f"/databases/{did}/query", body)
        batch = res.get("results", [])
        rows.extend(batch)
        if not res.get("has_more"):
            break
        if not args.all and len(rows) >= args.limit:
            rows = rows[: args.limit]
            break
        cursor = res.get("next_cursor")

    if args.json:
        out = [
            {
                "id": r.get("id"),
                "id_hex": api.hex32(r.get("id", "")),
                "url": r.get("url"),
                "title": props_mod.extract_title(r),
                "archived": r.get("archived", False),
                "last_edited_time": r.get("last_edited_time"),
                "props": props_mod.simplify_props(r.get("properties", {})),
            }
            for r in rows
        ]
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    if not rows:
        print("No rows found.")
        return
    for row in rows:
        props = row.get("properties", {})
        parts = []
        for k, v in props.items():
            val = props_mod.extract_prop_value(v)
            if val:
                parts.append(f"{k}={val}")
        print(f"{row.get('id')} | " + " | ".join(parts))


def cmd_create(args):
    parent_id = api.normalize_id(args.parent_id)
    if args.db:
        db = api.api_request("GET", f"/databases/{parent_id}")
        db_props = db.get("properties", {})
        title_prop = args.title_prop
        if not title_prop:
            title_prop = next((k for k, v in db_props.items() if v.get("type") == "title"), "Name")
        properties: dict = {
            title_prop: {"title": markdown.md_to_rich_text(args.title)}
        }
        if args.props:
            extra = json.loads(args.props)
            for k, val in extra.items():
                if k not in db_props:
                    print(f"Error: unknown database property '{k}'. Valid: {', '.join(sorted(db_props))}", file=sys.stderr)
                    sys.exit(1)
                properties[k] = props_mod.coerce_prop_input(k, val, db_props[k])
        body: dict = {"parent": {"database_id": parent_id}, "properties": properties}
    else:
        body = {
            "parent": {"page_id": parent_id},
            "properties": {"title": {"title": markdown.md_to_rich_text(args.title)}},
        }

    raw_body = props_mod._read_text_arg(args, text_attr="body", file_attr="file", stdin_attr="stdin")
    blocks = markdown.md_to_blocks(raw_body) if raw_body else []
    if blocks:
        body["children"] = blocks[:100]

    res = api.api_request("POST", "/pages", body)
    created_id = res.get("id", "")
    # If >100 blocks, append remaining chunks
    for offset in range(100, len(blocks), 100):
        api.api_request("PATCH", f"/blocks/{created_id}/children", {"children": blocks[offset : offset + 100]})

    # Read-back verification
    verified = api.api_request("GET", f"/pages/{created_id}")
    if args.json:
        print(
            json.dumps(
                {
                    "id": verified.get("id"),
                    "id_hex": api.hex32(verified.get("id", "")),
                    "url": verified.get("url"),
                    "title": props_mod.extract_title(verified),
                    "props": props_mod.simplify_props(verified.get("properties", {})),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(f"Created page: {verified.get('id')} | {props_mod.extract_title(verified)}")


def cmd_append(args):
    pid = api.normalize_id(args.page_id)
    if args.json:
        blocks = json.loads(args.json)
    else:
        raw = props_mod._read_text_arg(args)
        blocks = markdown.md_to_blocks(raw)
    if not blocks:
        print("Error: no blocks to append.", file=sys.stderr)
        sys.exit(1)

    total_added = 0
    anchor = api.normalize_id(args.after) if args.after else None
    prepend = bool(args.prepend)

    for idx in range(0, len(blocks), 100):
        chunk = blocks[idx : idx + 100]
        payload: dict = {"children": chunk}
        version = api.NOTION_VERSION
        if prepend and idx == 0:
            version = api.NOTION_POS_VERSION
            payload["position"] = {"type": "start"}
        elif anchor:
            payload["after"] = anchor
        res = api.api_request("PATCH", f"/blocks/{pid}/children", payload, version=version)
        added = res.get("results", [])
        total_added += len(added)
        if added and (anchor or prepend):
            anchor = added[-1].get("id")
            prepend = False

    print(f"Appended {total_added} block(s) to {pid}")


def cmd_add_row(args):
    tid = api.normalize_id(args.table_id)
    cells = [markdown.md_to_rich_text(c) for c in args.cells]
    payload: dict = {
        "children": [{"object": "block", "type": "table_row", "table_row": {"cells": cells}}]
    }
    if args.after:
        payload["after"] = api.normalize_id(args.after)
    res = api.api_request("PATCH", f"/blocks/{tid}/children", payload)
    added = res.get("results", [])
    rid = added[0].get("id") if added else ""
    print(f"Added table row {rid} to {tid}")


def cmd_set_status(args):
    pid = api.normalize_id(args.page_id)
    before = api.api_request("GET", f"/pages/{pid}")
    props = before.get("properties", {})
    prop_name = args.prop
    if prop_name not in props:
        print(f"Error: property '{prop_name}' not found on page {pid}. Available: {', '.join(sorted(props))}", file=sys.stderr)
        sys.exit(1)

    old_status = props_mod.extract_prop_value(props[prop_name])
    prop_payload = props_mod.coerce_prop_input(prop_name, args.status, props[prop_name])
    api.api_request("PATCH", f"/pages/{pid}", {"properties": {prop_name: prop_payload}})

    # Mandatory read-back check
    after = api.api_request("GET", f"/pages/{pid}")
    actual = props_mod.extract_prop_value((after.get("properties") or {}).get(prop_name, {}))
    if actual != args.status:
        print(f"Error: status read-back mismatch on {pid}: expected '{args.status}', got '{actual}'.", file=sys.stderr)
        sys.exit(1)

    comment_meta = None
    comment_text = None
    if args.comment_file:
        comment_text = Path(args.comment_file).expanduser().read_text(encoding="utf-8")
    elif args.comment:
        comment_text = args.comment
    if comment_text is not None:
        comment_meta = props_mod.post_verified_comments(
            pid,
            comment_text,
            mention_spec=args.mention,
            truncate=args.truncate_comment,
        )

    out = {
        "state": "ok",
        "page_id": after.get("id"),
        "page_id_hex": api.hex32(after.get("id", "")),
        "title": props_mod.extract_title(after),
        "property": prop_name,
        "before": old_status,
        "after": actual,
        "comment_posted": comment_meta is not None,
        "comment": comment_meta,
    }
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        c_note = f" (+ {comment_meta['parts']} verified comment)" if comment_meta else ""
        print(f"Updated {api.hex32(pid)} | {props_mod.extract_title(after)} | {prop_name}: {old_status} -> {actual}{c_note}")


def cmd_update_props(args):
    pid = api.normalize_id(args.page_id)
    before = api.api_request("GET", f"/pages/{pid}")
    page_props = before.get("properties", {})

    updates_in: dict = {}
    if args.props:
        updates_in.update(json.loads(args.props))
    for item in args.set or []:
        if "=" not in item:
            print(f"Error: --set '{item}' must be Key=Value.", file=sys.stderr)
            sys.exit(2)
        k, v = item.split("=", 1)
        updates_in[k.strip()] = v

    if not updates_in and not args.archive and not args.unarchive:
        print("Error: provide --set Key=Value, --props '<json>', --archive, or --unarchive.", file=sys.stderr)
        sys.exit(2)

    patch_props: dict = {}
    before_vals: dict = {}
    for k, val in updates_in.items():
        if k not in page_props:
            print(f"Error: property '{k}' not on page {pid}. Available: {', '.join(sorted(page_props))}", file=sys.stderr)
            sys.exit(1)
        before_vals[k] = props_mod.extract_prop_structured(page_props[k])
        patch_props[k] = props_mod.coerce_prop_input(k, val, page_props[k])

    payload: dict = {}
    if patch_props:
        payload["properties"] = patch_props
    if args.archive:
        payload["archived"] = True
    elif args.unarchive:
        payload["archived"] = False

    api.api_request("PATCH", f"/pages/{pid}", payload)
    after = api.api_request("GET", f"/pages/{pid}")
    after_props = after.get("properties", {})
    after_vals = {k: props_mod.extract_prop_structured(after_props.get(k, {})) for k in updates_in}

    if args.archive and not after.get("archived"):
        print(f"Error: archive read-back failed for {pid}.", file=sys.stderr)
        sys.exit(1)
    if args.unarchive and after.get("archived"):
        print(f"Error: unarchive read-back failed for {pid}.", file=sys.stderr)
        sys.exit(1)

    out = {
        "state": "ok",
        "page_id": after.get("id"),
        "page_id_hex": api.hex32(after.get("id", "")),
        "title": props_mod.extract_title(after),
        "archived": after.get("archived", False),
        "before": before_vals,
        "after": after_vals,
    }
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        diffs = [f"{k}: {before_vals[k]} -> {after_vals[k]}" for k in updates_in]
        if args.archive:
            diffs.append("archived=True")
        elif args.unarchive:
            diffs.append("archived=False")
        print(f"Updated {api.hex32(pid)} | {props_mod.extract_title(after)} | " + "; ".join(diffs))


def cmd_comment(args):
    pid = api.normalize_id(args.page_id)
    text = props_mod._read_text_arg(args)
    meta = props_mod.post_verified_comments(
        pid,
        text,
        mention_spec=args.mention,
        truncate=args.truncate,
    )
    out = {"state": "ok", "page_id_hex": api.hex32(pid), **meta}
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print(f"Posted {meta['parts']} verified comment(s) to {api.hex32(pid)} (ids: {', '.join(meta['comment_ids'])})")


def cmd_comments(args):
    pid = api.normalize_id(args.page_id)
    items = props_mod.fetch_comments(pid)
    if args.limit and args.limit > 0:
        items = items[-args.limit :]
    parsed = []
    for c in items:
        cb = c.get("created_by") or {}
        rt = c.get("rich_text", [])
        mentions = [
            api.hex32(((s.get("mention") or {}).get("user") or {}).get("id", ""))
            for s in rt
            if s.get("type") == "mention" and (s.get("mention") or {}).get("type") == "user"
        ]
        parsed.append(
            {
                "id": c.get("id"),
                "created_time": c.get("created_time"),
                "created_by_id": cb.get("id"),
                "text": markdown.rich_text_to_str(rt),
                "plain_text": "".join(s.get("plain_text", "") for s in rt),
                "user_mentions": mentions,
            }
        )
    if args.json:
        print(json.dumps(parsed, indent=2, ensure_ascii=False))
        return
    if not parsed:
        print("No comments.")
        return
    for c in parsed:
        print(f"[{c['created_time']}] ({c['id']}) {c['text']}")
