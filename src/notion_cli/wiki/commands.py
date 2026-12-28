"""Core wiki CLI subcommands (use, list, orient, recent, log, init-home, init, check)."""

from __future__ import annotations

import json
import re
import sys

from notion_cli import api
from notion_cli import markdown
from notion_cli import props as props_mod
from notion_cli.wiki import config as wiki_config
from notion_cli.wiki import rules as wiki_rules

def cmd_wiki_use(args):
    pid = api.hex32(args.registry_page)
    page = api.api_request("GET", f"/pages/{pid}")
    blocks = api.fetch_children(pid)
    has_table = any(b.get("type") == "table" for b in blocks)
    if not has_table:
        print(f"Error: page '{props_mod.extract_title(page)}' ({pid}) has no registry table.", file=sys.stderr)
        sys.exit(1)
    cfg = wiki_config.load_wiki_config()
    cfg["registry"] = pid
    cfg_path = wiki_config.save_wiki_config(cfg)
    if args.json:
        print(json.dumps({"registry": pid, "title": props_mod.extract_title(page), "config": str(cfg_path)}, indent=2))
    else:
        print(f"Registry set to '{props_mod.extract_title(page)}' ({pid}) in {cfg_path}")


def cmd_wiki_list(args):
    state = wiki_config.load_tidy_state()
    local_failed = state.get("failed", {})
    try:
        wikis, _, _ = wiki_config.load_wiki_registry(raise_on_error=True)
    except api.NotionAPIError as exc:
        if local_failed:
            for rec in local_failed.values():
                print(
                    wiki_config.format_failure_notice(
                        rec.get("wiki", "unknown"),
                        rec.get("reason", "unknown"),
                        rec.get("state_text", "The live page did not change."),
                    ),
                    file=sys.stderr,
                )
        print(str(exc), file=sys.stderr)
        sys.exit(1)

    if args.json:
        out = []
        for w in wikis:
            item = dict(w)
            if w["name"] in local_failed:
                item["tidy_failed"] = local_failed[w["name"]]
            out.append(item)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    for rec in local_failed.values():
        print(
            wiki_config.format_failure_notice(
                rec.get("wiki", "unknown"),
                rec.get("reason", "unknown"),
                rec.get("state_text", "The live page did not change."),
            )
        )
        print()
    for w in wikis:
        print(f"{w['name']} | {w['type']} | {w['scope']} | {w['status']}")


def cmd_wiki_orient(args):
    state = wiki_config.load_tidy_state()
    try:
        wikis, _, _ = wiki_config.load_wiki_registry(raise_on_error=True)
    except api.NotionAPIError as exc:
        for rec in state.get("failed", {}).values():
            print(
                wiki_config.format_failure_notice(
                    rec.get("wiki", "unknown"),
                    rec.get("reason", "unknown"),
                    rec.get("state_text", "The live page did not change."),
                ),
                file=sys.stderr,
            )
        print(str(exc), file=sys.stderr)
        sys.exit(1)

    wiki = wiki_config.resolve_wiki(wikis, args.name)
    disc = wiki_rules.discover_local_rules(wiki)
    rules = disc["rules"]
    hints = disc["hints"]
    meta = disc["meta"]

    notices: list[str] = []
    failure_rec = wiki_config.get_wiki_failure_record(wiki["name"], rules)

    # Index blocks
    index_blocks = disc["index_blocks"]
    if index_blocks is None and wiki.get("index_id"):
        index_blocks = api.fetch_children(wiki["index_id"])
    index_blocks = index_blocks or []

    if rules.get("index") == "inline" or (wiki.get("index_id") and wiki.get("index_id") == wiki.get("log_id")):
        idx_sec, idx_found = markdown.slice_section_blocks(index_blocks, "Index")
        idx_render_blocks = idx_sec[1:] if idx_found else [b for b in index_blocks if b.get("type") != "heading_2"]
        if idx_found:
            notices.append(f"[Index sliced from inline landing page; run `notion-cli read {wiki['index_id']}` for full page]")
    else:
        idx_render_blocks = index_blocks

    raw_index_lines = markdown.render_blocks(idx_render_blocks, show_ids=False, max_depth=2)
    clipped_count = 0
    index_lines: list[str] = []
    for ln in raw_index_lines:
        if args.full:
            index_lines.append(ln)
        else:
            c_ln, was_clipped = wiki_rules.clip_index_line(ln, 160)
            if was_clipped:
                clipped_count += 1
            index_lines.append(c_ln)
    if clipped_count:
        notices.append(f"[clipped {clipped_count} Index line(s) to 160 chars; pass --full for full lines]")

    # Log entries (NEVER fetch if log == retired!)
    log_mode = rules.get("log", "page")
    log_info = None
    if log_mode == "retired":
        log_section_lines = ["Log: retired (not fetched)."]
    elif not wiki.get("log_id"):
        log_section_lines = ["Log: none configured."]
    else:
        inline_src = index_blocks if (log_mode == "inline" or wiki["index_id"] == wiki["log_id"]) else None
        try:
            log_info = wiki_rules._fetch_newest_log_entries(
                wiki["log_id"], rules, args.entries, inline_blocks=inline_src, raise_on_error=True
            )
            log_section_lines = []
            for ent in log_info["entries"]:
                log_section_lines.extend(markdown.render_blocks(ent["blocks"], show_ids=False, max_depth=2, raise_on_error=True))
            if not log_section_lines:
                log_section_lines = ["(no dated entries found)"]
            if log_info["has_more"]:
                notices.append(
                    f"[showing newest {len(log_info['entries'])} Log entries; more exist — pass `--entries {args.entries * 3}` or run `notion-cli read {wiki['log_id']}`]"
                )
        except api.NotionAPIError as exc:
            log_section_lines = [f"(could not read Log: {exc.message})"]

    due = wiki_config.maintenance_due_reason(rules, log_chars=(log_info["log_chars"] if log_info else None))
    if meta.get("had_other_sections"):
        notices.append(f"[Schema shows Local conventions only; run `notion-cli read {disc['rules_page_id']}` for full Schema]")

    if args.json:
        out = {
            "wiki": wiki,
            "rules": rules,
            "hints": hints,
            "maintenance_due": due,
            "failure": failure_rec,
            "index": index_lines,
            "log": log_section_lines,
            "notices": notices,
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    out_lines: list[str] = [f"# {wiki['name']}"]
    out_lines.append(f"Type: {wiki['type']} | Status: {wiki['status']} | Index: {wiki['index_id']} | Log: {'retired' if log_mode == 'retired' else wiki['log_id']}")
    if failure_rec:
        out_lines.append("")
        out_lines.append(
            wiki_config.format_failure_notice(
                failure_rec.get("wiki", wiki["name"]),
                failure_rec.get("reason", "unknown"),
                failure_rec.get("state_text", "The live page did not change."),
            )
        )
    if due:
        out_lines.append(f"maintenance due: {due}")

    out_lines.append("")
    out_lines.append("## Local conventions")
    if meta["found"]:
        out_lines.append("```text")
        out_lines.append(wiki_rules.serialize_local_rules(rules, meta.get("key_order")))
        out_lines.append("```")
        out_lines.extend(hints)
    else:
        out_lines.append("(defaults — no Local conventions block on Schema/landing page)")

    out_lines.append("")
    out_lines.append(f"## Recent Log (newest {args.entries})")
    log_text = "\n".join(log_section_lines)
    # Cap huge non-full orient output safely at 11,500 chars total, never silently
    header_len = sum(len(x) + 1 for x in out_lines)
    idx_text = "\n".join(index_lines)
    if not args.full:
        max_log_budget = max(2500, 11000 - header_len - min(len(idx_text), 5500))
        if len(log_text) > max_log_budget:
            cut = log_text.rfind("\n", 0, max_log_budget)
            if cut < max_log_budget // 2:
                cut = max_log_budget
            total_l = len(log_text)
            log_text = log_text[:cut].rstrip()
            notices.append(
                f"[truncated Recent Log to {len(log_text)} of {total_l} chars; pass --full or run `notion-cli read {wiki['log_id']}`]"
            )
    out_lines.append(log_text)

    out_lines.append("")
    out_lines.append("## Index")
    if not args.full:
        used_so_far = sum(len(x) + 1 for x in out_lines) + sum(len(n) + 1 for n in notices) + 200
        rem_idx = max(1500, 11800 - used_so_far)
        if len(idx_text) > rem_idx:
            cut = idx_text.rfind("\n", 0, rem_idx)
            if cut < rem_idx // 2:
                cut = rem_idx
            total_i = len(idx_text)
            idx_text = idx_text[:cut].rstrip()
            notices.append(
                f"[truncated Index to {len(idx_text)} of {total_i} chars; pass --full or run `notion-cli read {wiki['index_id']}`]"
            )
    out_lines.append(idx_text)

    if notices:
        out_lines.append("")
        out_lines.extend(notices)

    print("\n".join(out_lines))


def cmd_wiki_recent(args):
    wikis, _, _ = wiki_config.load_wiki_registry()
    targets = [wiki_config.resolve_wiki(wikis, n) for n in args.names] if args.names else wikis
    results = []
    for w in targets:
        try:
            disc = wiki_rules.discover_local_rules(w, raise_on_error=True)
            rules = disc["rules"]
            failure_rec = wiki_config.get_wiki_failure_record(w["name"], rules)
            if rules.get("log") == "retired":
                results.append({"name": w["name"], "status": "retired", "entries": [], "failure": failure_rec})
                continue
            if not w.get("log_id"):
                results.append({"name": w["name"], "status": "no_log", "entries": [], "failure": failure_rec})
                continue
            inline_src = None
            if rules.get("log") == "inline" or w["index_id"] == w["log_id"]:
                inline_src = disc["index_blocks"] or api.fetch_children(w["index_id"], raise_on_error=True)
            log_info = wiki_rules._fetch_newest_log_entries(
                w["log_id"], rules, args.entries, inline_blocks=inline_src, raise_on_error=True
            )
            rendered_entries = [
                "\n".join(markdown.render_blocks(ent["blocks"], show_ids=False, max_depth=1))
                for ent in log_info["entries"]
            ]
            results.append({"name": w["name"], "status": "ok", "entries": rendered_entries, "failure": failure_rec})
        except api.NotionAPIError as exc:
            results.append({"name": w["name"], "status": "error", "error": str(exc), "entries": []})

    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
        return

    for item in results:
        print(f"## {item['name']}")
        if item.get("failure"):
            frec = item["failure"]
            print(wiki_config.format_failure_notice(frec.get("wiki", item["name"]), frec.get("reason", ""), frec.get("state_text", "")))
        if item["status"] == "retired":
            print("Log retired (skipped).")
        elif item["status"] == "error":
            print(f"Error: {item['error']}")
        elif not item["entries"]:
            print("(no dated entries)")
        else:
            for e in item["entries"]:
                print(e)
        print()


def cmd_wiki_log(args):
    raw_text = props_mod._read_text_arg(args).strip()
    if not raw_text:
        print("Error: provide entry content via --file, --stdin, or --text.", file=sys.stderr)
        sys.exit(4)

    edate, heading_text, body_blocks = wiki_rules._parse_entry_markdown(raw_text)

    if len(raw_text) > 2500 and not args.allow_long:
        print(
            f"Error: entry is {len(raw_text)} characters (limit 2,500). Put the detail on a dedicated page and link it from the Log, or pass --allow-long.",
            file=sys.stderr,
        )
        sys.exit(4)
    if len(raw_text) > 1200:
        print(
            f"Warning: entry is {len(raw_text)} characters (>1,200). Put detailed notes on a dedicated page and link it.",
            file=sys.stderr,
        )

    try:
        wikis, _, _ = wiki_config.load_wiki_registry(raise_on_error=True)
    except api.NotionAPIError as exc:
        for rec in wiki_config.load_tidy_state().get("failed", {}).values():
            print(
                wiki_config.format_failure_notice(
                    rec.get("wiki", "unknown"),
                    rec.get("reason", "unknown"),
                    rec.get("state_text", "The live page did not change."),
                ),
                file=sys.stderr,
            )
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    wiki = wiki_config.resolve_wiki(wikis, args.name)
    disc = wiki_rules.discover_local_rules(wiki)
    rules = disc["rules"]

    failure_rec = wiki_config.get_wiki_failure_record(wiki["name"], rules)
    if failure_rec:
        print(
            wiki_config.format_failure_notice(
                failure_rec.get("wiki", wiki["name"]),
                failure_rec.get("reason", "unknown"),
                failure_rec.get("state_text", "The live page did not change."),
            ),
            file=sys.stderr,
        )

    log_mode = rules.get("log", "page")
    if log_mode == "retired":
        hint_note = f" Hints: {' '.join(disc['hints'])}" if disc["hints"] else ""
        print(f"Error: Log for '{wiki['name']}' is retired. Do not write to it.{hint_note}", file=sys.stderr)
        sys.exit(4)

    target_page_id = wiki.get("log_id", "")
    if not target_page_id:
        print(f"Error: wiki '{wiki['name']}' has no Log page ID.", file=sys.stderr)
        sys.exit(4)

    all_page_blocks = (
        disc["index_blocks"]
        if (log_mode == "inline" and disc["index_blocks"] is not None and wiki["index_id"] == target_page_id)
        else api.fetch_children(target_page_id)
    )

    # Locate target slice (whole page or Log section of inline page)
    log_section_anchor_id: str | None = None
    if log_mode == "inline" or wiki["index_id"] == target_page_id:
        sec, found = markdown.slice_section_blocks(all_page_blocks, "Log")
        if not found:
            print(
                f"Error: inline wiki '{wiki['name']}' has no Log heading; cannot guess insert position.",
                file=sys.stderr,
            )
            sys.exit(4)
        log_section_anchor_id = api.hex32(sec[0].get("id", ""))
        scope_blocks = sec[1:]
    else:
        scope_blocks = all_page_blocks

    order = rules.get("log_order", "newest-first")
    group = rules.get("log_group", "none")
    entry_type = rules.get("log_entry", "heading_2")
    day_mode = rules.get("log_day", "per-session")

    seg = wiki_rules.segment_log_blocks(scope_blocks, rules)
    entries = seg["entries"]

    # Ambiguity check 1: undated non-header headings with zero dated entries
    if not entries and not seg["month_headings"]:
        non_header_headings = [
            b for b in seg["header_blocks"]
            if b.get("type") in markdown.HEADING_LEVELS and markdown._norm_heading(markdown._block_plain_text(b)) != "log"
        ]
        if non_header_headings:
            print(
                f"Error: Log for '{wiki['name']}' has undated section headings and no dated entries; cannot guess insert position.",
                file=sys.stderr,
            )
            sys.exit(4)

    # Ambiguity check 2: existing entries run strictly opposite to configured log_order
    if len(entries) >= 2:
        first_d, last_d = entries[0]["date"], entries[-1]["date"]
        if order == "newest-first" and first_d < last_d:
            print(
                f"Error: Log dates appear oldest-first ({first_d} before {last_d}), conflicting with log_order: newest-first. Update Local conventions before writing.",
                file=sys.stderr,
            )
            sys.exit(4)
        if order == "oldest-first" and first_d > last_d:
            print(
                f"Error: Log dates appear newest-first ({first_d} before {last_d}), conflicting with log_order: oldest-first. Update Local conventions before writing.",
                file=sys.stderr,
            )
            sys.exit(4)

    # Determine per-day match before duplicate heading check
    same_day_entry = next((e for e in entries if e["date"] == edate), None) if day_mode == "per-day" else None

    # Duplicate check (skipped when merging bullets into an existing per-day heading)
    if same_day_entry is None:
        norm_new = re.sub(r"\s+", " ", heading_text.strip()).casefold()
        for ent in entries:
            norm_existing = re.sub(r"\s+", " ", ent["heading_text"].strip()).casefold()
            if norm_existing == norm_new:
                print(f"Error: duplicate entry heading already exists: '{heading_text}'.", file=sys.stderr)
                sys.exit(4)

    # Determine blocks to write and insertion anchor
    blocks_to_write: list[dict] = []
    insert_mode = "append"  # append | prepend | after
    anchor_id: str | None = None

    if same_day_entry is not None:
        if not body_blocks:
            print(f"Error: per-day entry for {edate.isoformat()} has no bullets to add.", file=sys.stderr)
            sys.exit(4)
        existing_texts = {markdown._block_plain_text(b).strip() for b in same_day_entry["blocks"][1:]}
        new_texts = [
            "".join(
                (s.get("text") or {}).get("content", s.get("plain_text", ""))
                for s in (b.get(b["type"]) or {}).get("rich_text", [])
            ).strip()
            for b in body_blocks
        ]
        non_empty_new = [t for t in new_texts if t]
        if non_empty_new and all(t in existing_texts for t in non_empty_new):
            print(f"Error: duplicate bullets for {edate.isoformat()}.", file=sys.stderr)
            sys.exit(4)
        blocks_to_write = body_blocks
        insert_mode = "after"
        if order == "oldest-first":
            anchor_id = api.hex32(same_day_entry["blocks"][-1].get("id", ""))
        else:
            anchor_id = api.hex32(same_day_entry["heading_block"].get("id", ""))
    else:
        heading_blk = wiki_rules._make_entry_heading_block(heading_text, entry_type)
        entry_blocks = [heading_blk] + body_blocks
        month_str = f"{edate.year:04d}-{edate.month:02d}"

        if group == "month":
            if month_str in seg["month_headings"]:
                m_blk = seg["month_headings"][month_str]
                blocks_to_write = entry_blocks
                if order == "newest-first":
                    insert_mode = "after"
                    anchor_id = api.hex32(m_blk.get("id", ""))
                else:
                    # Insert after the last entry in that month
                    same_m = [e for e in entries if e["month"] == month_str]
                    insert_mode = "after"
                    anchor_id = api.hex32(same_m[-1]["blocks"][-1].get("id", "")) if same_m else api.hex32(m_blk.get("id", ""))
            else:
                month_blk = {"object": "block", "type": "heading_2", "heading_2": {"rich_text": markdown.md_to_rich_text(month_str)}}
                blocks_to_write = [month_blk] + entry_blocks
                if order == "newest-first":
                    if seg["header_blocks"]:
                        insert_mode = "after"
                        anchor_id = api.hex32(seg["header_blocks"][-1].get("id", ""))
                    elif log_section_anchor_id:
                        insert_mode = "after"
                        anchor_id = log_section_anchor_id
                    elif entries or seg["month_headings"]:
                        insert_mode = "prepend"
                    else:
                        insert_mode = "append"
                else:
                    if log_section_anchor_id and scope_blocks:
                        insert_mode = "after"
                        anchor_id = api.hex32(scope_blocks[-1].get("id", ""))
                    elif log_section_anchor_id:
                        insert_mode = "after"
                        anchor_id = log_section_anchor_id
                    else:
                        insert_mode = "append"
        else:
            blocks_to_write = entry_blocks
            if order == "newest-first":
                if entries:
                    first_entry_id = api.hex32(entries[0]["heading_block"].get("id", ""))
                    idx_first = next(
                        (i for i, b in enumerate(all_page_blocks) if api.hex32(b.get("id", "")) == first_entry_id),
                        0,
                    )
                    if idx_first == 0:
                        insert_mode = "prepend"
                    else:
                        insert_mode = "after"
                        anchor_id = api.hex32(all_page_blocks[idx_first - 1].get("id", ""))
                elif seg["header_blocks"]:
                    insert_mode = "after"
                    anchor_id = api.hex32(seg["header_blocks"][-1].get("id", ""))
                elif log_section_anchor_id:
                    insert_mode = "after"
                    anchor_id = log_section_anchor_id
                else:
                    insert_mode = "append"
            else:
                if log_section_anchor_id and scope_blocks:
                    insert_mode = "after"
                    anchor_id = api.hex32(scope_blocks[-1].get("id", ""))
                elif log_section_anchor_id:
                    insert_mode = "after"
                    anchor_id = log_section_anchor_id
                else:
                    insert_mode = "append"

    if args.dry_run:
        plan_obj = {
            "dry_run": True,
            "wiki": wiki["name"],
            "page_id": target_page_id,
            "insert_mode": insert_mode,
            "anchor_id": anchor_id,
            "blocks_count": len(blocks_to_write),
            "heading": heading_text,
        }
        if args.json:
            print(json.dumps(plan_obj, indent=2, ensure_ascii=False))
        else:
            print(f"[dry-run] Would write {len(blocks_to_write)} block(s) to {wiki['name']} ({target_page_id}) via {insert_mode}" + (f" after {anchor_id}" if anchor_id else ""))
        return

    # Execute write in chunks of 100
    # Notion's PATCH /blocks/{id}/children with `after` or `position: start` returns
    # the newly inserted blocks PLUS subsequent pre-existing sibling blocks (up to 100).
    # Filter against pre-existing IDs so we track ONLY the newly created blocks.
    existing_ids_before = {api.hex32(b.get("id", "")) for b in all_page_blocks if b.get("id")}
    created_ids: list[str] = []
    cur_anchor = anchor_id
    cur_prepend = insert_mode == "prepend"
    for offset in range(0, len(blocks_to_write), 100):
        chunk = blocks_to_write[offset : offset + 100]
        payload: dict = {"children": chunk}
        version = api.NOTION_VERSION
        if cur_prepend and offset == 0:
            version = api.NOTION_POS_VERSION
            payload["position"] = {"type": "start"}
        elif cur_anchor:
            payload["after"] = cur_anchor
        res = api.api_request("PATCH", f"/blocks/{target_page_id}/children", payload, version=version)
        raw_res = res.get("results", [])
        added = [b for b in raw_res if api.hex32(b.get("id", "")) not in existing_ids_before][: len(chunk)]
        for b in added:
            hid = api.hex32(b.get("id", ""))
            if hid:
                created_ids.append(hid)
                existing_ids_before.add(hid)
        if added and (cur_anchor or cur_prepend):
            cur_anchor = added[-1].get("id")
            cur_prepend = False

    # Update Last updated if present
    updated_lu = wiki_rules._update_last_updated_block(all_page_blocks, wiki_config._today_date().isoformat())

    # Mandatory read-back verification (entry + both neighbours)
    try:
        verify_blocks = api.fetch_children(target_page_id, raise_on_error=True)
    except api.NotionAPIError as exc:
        print(
            f"Error: read-back failed after writing '{heading_text}' (created_ids={created_ids}) to {wiki['name']} ({target_page_id}): {exc.message}",
            file=sys.stderr,
        )
        sys.exit(5)
    id_positions = {api.hex32(b.get("id", "")): idx for idx, b in enumerate(verify_blocks)}
    missing = [cid for cid in created_ids if cid not in id_positions]
    if not created_ids or missing:
        print(
            f"Error: read-back verification failed on {wiki['name']} ({target_page_id}). Written heading: '{heading_text}' (created_ids={created_ids}, missing={missing}).",
            file=sys.stderr,
        )
        sys.exit(5)

    first_pos = min(id_positions[cid] for cid in created_ids)
    last_pos = max(id_positions[cid] for cid in created_ids)
    prev_blk = verify_blocks[first_pos - 1] if first_pos > 0 else None
    next_blk = verify_blocks[last_pos + 1] if last_pos + 1 < len(verify_blocks) else None
    written_slice = verify_blocks[first_pos : last_pos + 1]

    # Check maintenance due
    log_chars = len("\n".join(markdown.render_blocks(verify_blocks, show_ids=False, max_depth=1))) if log_mode == "page" else None
    due = wiki_config.maintenance_due_reason(rules, log_chars=log_chars)

    if args.json:
        out = {
            "ok": True,
            "wiki": wiki["name"],
            "page_id": target_page_id,
            "created_ids": created_ids,
            "last_updated_block": updated_lu,
            "previous": markdown.render_blocks([prev_blk], show_ids=False, max_depth=1)[0] if prev_blk else None,
            "written": markdown.render_blocks(written_slice, show_ids=False, max_depth=1),
            "next": markdown.render_blocks([next_blk], show_ids=False, max_depth=1)[0] if next_blk else None,
            "maintenance_due": due,
        }
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    print(f"Logged to {wiki['name']} ({target_page_id}): {heading_text}")
    if updated_lu:
        print(f"Updated Last updated block: {updated_lu}")
    print("Read-back:")
    if prev_blk:
        print("  [before] " + " ".join(markdown.render_blocks([prev_blk], show_ids=False, max_depth=1)))
    for ln in markdown.render_blocks(written_slice, show_ids=False, max_depth=1):
        print("  [wrote]  " + ln)
    if next_blk:
        print("  [after]  " + " ".join(markdown.render_blocks([next_blk], show_ids=False, max_depth=1)))
    if due:
        print(f"maintenance due: {due}")


def cmd_wiki_init_home(args):
    parent_id = api.hex32(args.parent)
    title = args.title or "Wiki Home"
    existing_children = api.fetch_children(parent_id)
    dup_id = wiki_config._find_child_page_id(existing_children, title)
    if dup_id:
        print(
            f"Error: a page named '{title}' already exists under {parent_id} ({dup_id}). Will not create a duplicate.",
            file=sys.stderr,
        )
        sys.exit(4)

    today_str = wiki_config._today_date().isoformat()
    created: dict[str, str] = {}
    try:
        home = wiki_rules._create_page_raw(parent_id, title, f"Wiki federation home.\n\nLast updated: {today_str}\n")
        created["wiki_home"] = api.hex32(home["id"])

        schema = wiki_rules._create_page_raw(created["wiki_home"], "Schema", wiki_config.GENERIC_HOME_SCHEMA_MD)
        created["schema"] = api.hex32(schema["id"])

        log_md = f"Cross-cutting wiki events.\n\nLast updated: {today_str}\n\n## {today_str} — Wiki Home created\n- Created Wiki Home with Index, Log, and Schema.\n"
        log_pg = wiki_rules._create_page_raw(created["wiki_home"], "Log", log_md)
        created["log"] = api.hex32(log_pg["id"])

        index_md = "\n".join(
            [
                "The federation registry. One row per wiki.",
                f"Last updated: {today_str}",
                "# Registry",
                "| Wiki | Type | Scope | Maintainer | Status | Index | Log |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        idx_pg = wiki_rules._create_page_raw(created["wiki_home"], "Index", index_md)
        created["index"] = api.hex32(idx_pg["id"])

        cfg = wiki_config.load_wiki_config()
        cfg["registry"] = created["index"]
        cfg_path = wiki_config.save_wiki_config(cfg)
    except api.NotionAPIError as exc:
        print(f"Error during init-home: {exc}", file=sys.stderr)
        print(f"Created pages so far: {json.dumps(created)}", file=sys.stderr)
        if "index" in created:
            print(f"Next step: run `notion-cli wiki use {created['index']}`", file=sys.stderr)
        elif "wiki_home" in created:
            print(f"Next step: inspect {created['wiki_home']} and create any missing child pages (Schema, Log, Index), then run `notion-cli wiki use <index_id>`.", file=sys.stderr)
        sys.exit(1)

    out = {"ok": True, **created, "config": str(cfg_path)}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Created {title} ({created['wiki_home']})")
        print(f"  Index (registry): {created['index']}")
        print(f"  Log:              {created['log']}")
        print(f"  Schema:           {created['schema']}")
        print(f"Saved registry in {cfg_path}")


def cmd_wiki_init(args):
    wikis, table_id, home_id = wiki_config.load_wiki_registry()
    if not table_id:
        print("Error: registry Index page has no Registry table.", file=sys.stderr)
        sys.exit(1)

    name = args.name.strip()
    if any(w["name"].casefold() == name.casefold() for w in wikis):
        print(f"Error: wiki '{name}' already exists in the registry. Will not create a duplicate.", file=sys.stderr)
        sys.exit(4)

    parent_id = api.hex32(args.parent) if args.parent else home_id
    if not parent_id:
        print("Error: could not determine parent page; pass --parent <page_id>.", file=sys.stderr)
        sys.exit(1)

    existing_children = api.fetch_children(parent_id)
    dup_id = wiki_config._find_child_page_id(existing_children, name)
    if dup_id:
        print(
            f"Error: a child page named '{name}' already exists under {parent_id} ({dup_id}). Will not create a duplicate.",
            file=sys.stderr,
        )
        sys.exit(4)

    today_str = wiki_config._today_date().isoformat()
    maintainer = args.maintainer or "Shared"
    created: dict[str, str] = {}
    try:
        land = wiki_rules._create_page_raw(
            parent_id,
            name,
            f"Type: {args.type} · Maintainer: {maintainer} · Last updated: {today_str} · Status: Current\n\n{args.scope}\n",
        )
        created["landing"] = api.hex32(land["id"])

        idx_md = "\n".join(
            [
                f"Map of the {name} wiki. One-line summary per page.",
                f"Last updated: {today_str}",
                "# Concepts",
                "# Components",
                "# Decisions",
                "# Runbooks",
                "# Sessions",
            ]
        )
        idx = wiki_rules._create_page_raw(created["landing"], "Index", idx_md)
        created["index"] = api.hex32(idx["id"])

        log_md = "\n".join(
            [
                f"Chronological log for {name}.",
                f"Last updated: {today_str}",
                f"## {today_str} — Wiki created",
                f"- Initialized {name} ({args.type}): {args.scope}.",
            ]
        )
        lg = wiki_rules._create_page_raw(created["landing"], "Log", log_md)
        created["log"] = api.hex32(lg["id"])

        schema_md = "\n".join(
            [
                f"Local schema delta for {name}.",
                "## Local conventions",
                "```plain text",
                "wiki-rules: 1",
                "index: page",
                "log: page",
                "log_order: newest-first",
                "log_group: none",
                "log_entry: heading_2",
                "log_day: per-session",
                "maintenance: auto",
                "```",
            ]
        )
        sch = wiki_rules._create_page_raw(created["landing"], "Schema", schema_md)
        created["schema"] = api.hex32(sch["id"])

        # Add registry row LAST so no half-made wiki is registered
        cells = [
            markdown.md_to_rich_text(name),
            markdown.md_to_rich_text(args.type),
            markdown.md_to_rich_text(args.scope),
            markdown.md_to_rich_text(maintainer),
            markdown.md_to_rich_text("Current"),
            markdown.md_to_rich_text(f"[Open](notion://{created['index']})"),
            markdown.md_to_rich_text(f"[Open](notion://{created['log']})"),
        ]
        api.api_request(
            "PATCH",
            f"/blocks/{table_id}/children",
            {"children": [{"object": "block", "type": "table_row", "table_row": {"cells": cells}}]},
            raise_on_error=True,
        )
    except api.NotionAPIError as exc:
        print(f"Error during wiki init: {exc}", file=sys.stderr)
        print(f"Created pages so far: {json.dumps(created)}", file=sys.stderr)
        if "index" in created and "log" in created:
            print(
                f"Next step: add the registry row with `notion-cli add-row {table_id} \"{name}\" \"{args.type}\" \"{args.scope}\" \"{maintainer}\" \"Current\" \"[Open](notion://{created['index']})\" \"[Open](notion://{created['log']})\"`",
                file=sys.stderr,
            )
        else:
            print("Next step: finish creating missing child pages under landing, then add the registry row.", file=sys.stderr)
        sys.exit(1)

    out = {"ok": True, "name": name, **created, "registry_table": table_id}
    if args.json:
        print(json.dumps(out, indent=2))
    else:
        print(f"Initialized wiki '{name}'")
        print(f"  Landing: {created['landing']}")
        print(f"  Index:   {created['index']}")
        print(f"  Log:     {created['log']}")
        print(f"  Schema:  {created['schema']}")
        print(f"  Registered in table {table_id}")


def cmd_wiki_check(args):
    wikis, _, _ = wiki_config.load_wiki_registry()
    targets = [wiki_config.resolve_wiki(wikis, n) for n in args.names] if args.names else wikis
    results = []
    any_fail = False

    for w in targets:
        rec = {
            "name": w["name"],
            "ok": True,
            "landing": "skip",
            "index": "skip",
            "log": "skip",
            "first_link": "none",
            "errors": [],
        }
        try:
            disc = wiki_rules.discover_local_rules(w, raise_on_error=True)
            rules = disc["rules"]
            landing_id = disc["landing_id"] or w.get("landing_id", "")
            index_id = w.get("index_id", "")
            log_id = w.get("log_id", "")

            if landing_id:
                try:
                    lp = api.api_request("GET", f"/pages/{landing_id}", raise_on_error=True)
                    if lp.get("archived"):
                        rec["landing"] = "archived"
                        rec["errors"].append(f"landing {landing_id} is archived")
                    else:
                        rec["landing"] = "ok"
                except api.NotionAPIError as exc:
                    rec["landing"] = "fail"
                    rec["errors"].append(f"landing {landing_id}: {exc.message}")
            else:
                rec["landing"] = "missing"
                rec["errors"].append("landing page ID could not be resolved")

            idx_blocks = disc["index_blocks"]
            if index_id:
                try:
                    ip = api.api_request("GET", f"/pages/{index_id}", raise_on_error=True)
                    if ip.get("archived"):
                        rec["index"] = "archived"
                        rec["errors"].append(f"index {index_id} is archived")
                    else:
                        rec["index"] = "ok"
                        if idx_blocks is None:
                            idx_blocks = api.fetch_children(index_id, raise_on_error=True)
                except api.NotionAPIError as exc:
                    rec["index"] = "fail"
                    rec["errors"].append(f"index {index_id}: {exc.message}")
            else:
                rec["index"] = "missing"
                rec["errors"].append("missing index ID")

            if rules.get("log") == "retired":
                rec["log"] = "retired (skipped)"
            elif log_id:
                try:
                    lgp = api.api_request("GET", f"/pages/{log_id}", raise_on_error=True)
                    if lgp.get("archived"):
                        rec["log"] = "archived"
                        rec["errors"].append(f"log {log_id} is archived")
                    else:
                        rec["log"] = "ok"
                except api.NotionAPIError as exc:
                    rec["log"] = "fail"
                    rec["errors"].append(f"log {log_id}: {exc.message}")
            else:
                rec["log"] = "missing"
                rec["errors"].append("missing log ID")

            # Check first Index link (fetch table rows if Index uses a table)
            if idx_blocks:
                expanded = []
                for b in idx_blocks:
                    if b.get("type") == "table":
                        b_copy = dict(b)
                        b_copy["children"] = api.fetch_children(api.hex32(b["id"]), raise_on_error=True)
                        expanded.append(b_copy)
                    else:
                        expanded.append(b)
                skip_self = {x for x in (index_id, log_id, landing_id, disc.get("schema_id", "")) if x}
                links = [lid for lid in wiki_config._extract_all_page_ids_from_blocks(expanded) if lid not in skip_self]
                if links:
                    first_id = links[0]
                    try:
                        fp = api.api_request("GET", f"/pages/{first_id}", raise_on_error=True)
                        if fp.get("archived"):
                            rec["first_link"] = f"archived ({first_id})"
                            rec["errors"].append(f"first link {first_id} is archived")
                        else:
                            rec["first_link"] = f"ok ({first_id})"
                    except api.NotionAPIError as exc:
                        rec["first_link"] = f"fail ({first_id})"
                        rec["errors"].append(f"first link {first_id}: {exc.message}")
        except api.NotionAPIError as exc:
            rec["errors"].append(exc.message)

        if rec["errors"]:
            rec["ok"] = False
            any_fail = True
        results.append(rec)

    if args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        for r in results:
            tag = "PASS" if r["ok"] else "FAIL"
            detail = f"landing={r['landing']} index={r['index']} log={r['log']} first_link={r['first_link']}"
            if r["errors"]:
                detail += " | " + "; ".join(r["errors"])
            print(f"[{tag}] {r['name']}: {detail}")
    if any_fail:
        sys.exit(1)
