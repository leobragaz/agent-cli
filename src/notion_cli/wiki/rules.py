"""Wiki local conventions parsing, Log segmentation, and Log entry helpers."""

from __future__ import annotations

import datetime as dt
import re
import sys

from notion_cli import api
from notion_cli import markdown
from notion_cli.wiki import config as wiki_config

LOG_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:\b|[^0-9])")

MONTH_HEADING_RE = re.compile(r"^(\d{4})-(\d{2})$")

LAST_UPDATED_RE = re.compile(r"(last updated\s*[:\s]\s*)(\d{4}-\d{2}-\d{2})", re.IGNORECASE)


def parse_local_rules_from_blocks(blocks: list[dict]) -> tuple[dict[str, str], list[str], dict]:
    """Extract Local conventions rules block and routing hints from a page's blocks."""
    rules = dict(wiki_config.DEFAULT_WIKI_RULES)
    hints: list[str] = []
    meta = {
        "found": False,
        "heading_id": "",
        "code_block_id": "",
        "key_order": [],
        "section_blocks": [],
        "had_other_sections": False,
    }
    section, found = markdown.slice_section_blocks(blocks, "Local conventions")
    if not found:
        return rules, hints, meta

    meta["found"] = True
    meta["heading_id"] = api.hex32(section[0].get("id", ""))
    meta["section_blocks"] = section
    meta["had_other_sections"] = len(section) < len(blocks)

    code_seen = False
    for blk in section[1:]:
        btype = blk.get("type", "")
        if btype == "code" and not code_seen:
            code_seen = True
            meta["code_block_id"] = api.hex32(blk.get("id", ""))
            code_text = markdown._block_plain_text(blk)
            for raw_line in code_text.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k = k.strip().lower()
                v = v.strip()
                if k:
                    rules[k] = v
                    if k not in meta["key_order"]:
                        meta["key_order"].append(k)
        else:
            rendered = markdown.render_blocks([blk], show_ids=False, max_depth=1)
            hints.extend(rendered)
    return rules, hints, meta


def serialize_local_rules(rules: dict[str, str], key_order: list[str] | None = None) -> str:
    """Format local rules code block cleanly, keeping non-default and state keys."""
    ordered: list[str] = ["wiki-rules"]
    for k in key_order or []:
        if k not in ordered:
            ordered.append(k)
    for k in (
        "index",
        "log",
        "log_order",
        "log_group",
        "log_entry",
        "log_day",
        "maintenance",
        "last_tidy",
        "tidy_failed",
        "tidy_lock",
    ):
        if k not in ordered:
            ordered.append(k)
    for k in sorted(rules):
        if k not in ordered:
            ordered.append(k)

    lines = []
    for k in ordered:
        v = str(rules.get(k, "")).strip()
        if k == "wiki-rules":
            lines.append(f"wiki-rules: {v or '1'}")
        elif k in ("last_tidy", "tidy_failed", "tidy_lock"):
            if v:
                lines.append(f"{k}: {v}")
        elif k in wiki_config.DEFAULT_WIKI_RULES:
            if (key_order and k in key_order) or v != wiki_config.DEFAULT_WIKI_RULES[k]:
                if v:
                    lines.append(f"{k}: {v}")
        elif v:
            lines.append(f"{k}: {v}")
    return "\n".join(lines)


def discover_local_rules(
    wiki: dict,
    *,
    cached_index_blocks: list[dict] | None = None,
    raise_on_error: bool = False,
) -> dict:
    """Discover and parse a wiki's Local conventions WITHOUT ever requesting its Log page."""
    index_id = wiki.get("index_id", "")
    log_id = wiki.get("log_id", "")
    explicit_schema = wiki.get("schema_id", "")
    landing_id = wiki.get("landing_id", "")
    schema_id = explicit_schema
    index_blocks = cached_index_blocks
    landing_blocks = None

    def _result(rules, hints, meta, rules_page_id):
        if index_id and log_id and index_id == log_id:
            if not meta["found"] or "index" not in meta["key_order"]:
                rules["index"] = "inline"
            if not meta["found"] or "log" not in meta["key_order"]:
                rules["log"] = "inline"
        return {
            "rules": rules,
            "hints": hints,
            "meta": meta,
            "found": meta["found"],
            "rules_page_id": rules_page_id,
            "schema_id": schema_id,
            "landing_id": landing_id,
            "index_blocks": index_blocks,
            "landing_blocks": landing_blocks,
        }

    # 1. Explicit schema_id (from extra config)
    if explicit_schema:
        s_blocks = api.fetch_children(explicit_schema, raise_on_error=raise_on_error)
        rules, hints, meta = parse_local_rules_from_blocks(s_blocks)
        if not landing_id:
            if index_id and index_id == log_id:
                landing_id = index_id
            elif index_id:
                try:
                    idx_pg = api.api_request("GET", f"/pages/{index_id}", raise_on_error=True)
                    p = idx_pg.get("parent") or {}
                    if p.get("type") == "page_id":
                        landing_id = api.hex32(p["page_id"])
                except api.NotionAPIError:
                    pass
        return _result(rules, hints, meta, explicit_schema)

    # 2. Check index_id itself (handles inline wikis and landing-as-index wikis like retired-log wikis)
    if index_id:
        if index_blocks is None:
            index_blocks = api.fetch_children(index_id, raise_on_error=raise_on_error)
        rules, hints, meta = parse_local_rules_from_blocks(index_blocks)
        if meta["found"]:
            if not landing_id:
                landing_id = index_id
            return _result(rules, hints, meta, index_id)
        child_schema = wiki_config._find_child_page_id(index_blocks, "Schema")
        if child_schema:
            schema_id = child_schema
            if not landing_id:
                landing_id = index_id
            s_blocks = api.fetch_children(schema_id, raise_on_error=raise_on_error)
            rules, hints, meta = parse_local_rules_from_blocks(s_blocks)
            return _result(rules, hints, meta, schema_id)

    # 3. Walk up from Index to landing page, then check Schema child or landing itself
    if not landing_id and index_id:
        if index_id == log_id:
            landing_id = index_id
        else:
            idx_pg = api.api_request("GET", f"/pages/{index_id}", raise_on_error=raise_on_error)
            p = idx_pg.get("parent") or {}
            if p.get("type") == "page_id" and p.get("page_id"):
                landing_id = api.hex32(p["page_id"])

    if landing_id and landing_id != index_id:
        try:
            landing_blocks = api.fetch_children(landing_id, raise_on_error=True)
        except api.NotionAPIError:
            landing_blocks = None
        if landing_blocks is not None:
            child_schema = wiki_config._find_child_page_id(landing_blocks, "Schema")
            if child_schema:
                schema_id = child_schema
                s_blocks = api.fetch_children(schema_id, raise_on_error=raise_on_error)
                rules, hints, meta = parse_local_rules_from_blocks(s_blocks)
                if meta["found"]:
                    return _result(rules, hints, meta, schema_id)
            l_rules, l_hints, l_meta = parse_local_rules_from_blocks(landing_blocks)
            if l_meta["found"]:
                return _result(l_rules, l_hints, l_meta, landing_id)
            return _result(
                dict(wiki_config.DEFAULT_WIKI_RULES),
                [],
                {"found": False, "heading_id": "", "code_block_id": "", "key_order": [], "section_blocks": [], "had_other_sections": False},
                schema_id or landing_id,
            )

    return _result(
        dict(wiki_config.DEFAULT_WIKI_RULES),
        [],
        {"found": False, "heading_id": "", "code_block_id": "", "key_order": [], "section_blocks": [], "had_other_sections": False},
        schema_id or landing_id or index_id,
    )


def _is_archive_pointer_block(blk: dict) -> bool:
    btype = blk.get("type", "")
    if btype not in ("callout", "quote", "paragraph"):
        return False
    txt = markdown._block_plain_text(blk).strip()
    low = txt.casefold()
    if low.startswith("older entries archived") or low.startswith("📜"):
        return True
    if btype in ("callout", "quote") and ("older entries archived" in low or ("log archive" in low and bool(wiki_config._extract_all_page_ids_from_blocks([blk])))):
        return True
    if btype == "paragraph" and low.startswith("log archive") and bool(wiki_config._extract_all_page_ids_from_blocks([blk])):
        return True
    return False


def _match_date_for_types(blk: dict, allowed_types: set[str]) -> dt.date | None:
    btype = blk.get("type", "")
    if btype not in allowed_types:
        return None
    raw = markdown._block_plain_text(blk).strip()
    cleaned = re.sub(r"^#+\s*", "", raw).strip()
    m = LOG_DATE_RE.match(cleaned)
    if not m:
        return None
    if btype == "paragraph":
        if not re.match(r"^\d{4}-\d{2}-\d{2}(?:\s+[—–\-(]|\s*:|\s*$)", cleaned):
            return None
    try:
        return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def extract_block_date(blk: dict, log_entry_mode: str = "heading_2") -> dt.date | None:
    allowed = {log_entry_mode} if log_entry_mode in ("heading_2", "heading_3", "paragraph") else {"heading_2"}
    return _match_date_for_types(blk, allowed)


def extract_month_heading(blk: dict) -> str | None:
    if blk.get("type") not in markdown.HEADING_LEVELS:
        return None
    cleaned = re.sub(r"^#+\s*", "", markdown._block_plain_text(blk).strip()).strip()
    m = MONTH_HEADING_RE.match(cleaned)
    if not m:
        return None
    yr, mo = int(m.group(1)), int(m.group(2))
    if 1 <= mo <= 12:
        return f"{yr:04d}-{mo:02d}"
    return None


def _entry_heading_level(blk: dict) -> int:
    btype = blk.get("type", "")
    if btype in markdown.HEADING_LEVELS:
        return markdown.HEADING_LEVELS[btype]
    return 4


def _resolve_active_entry_type(blocks: list[dict], rules: dict) -> set[str]:
    """Use configured log_entry type only; fall back only if page has zero matches for default heading_2."""
    configured = rules.get("log_entry", "heading_2")
    if configured in ("heading_3", "paragraph"):
        return {configured}
    if any(_match_date_for_types(b, {"heading_2"}) is not None for b in blocks):
        return {"heading_2"}
    if any(_match_date_for_types(b, {"heading_3"}) is not None for b in blocks):
        return {"heading_3"}
    if any(_match_date_for_types(b, {"paragraph"}) is not None for b in blocks):
        return {"paragraph"}
    return {"heading_2"}


def segment_log_blocks(blocks: list[dict], rules: dict) -> dict:
    """Split a Log block list into header_blocks, entries, and trailing/standing blocks.

    Undated sub-headings deeper than an entry's heading stay inside that entry.
    Archive pointer callouts are kept in standing_blocks so they are never swallowed into entries.
    """
    active_types = _resolve_active_entry_type(blocks, rules)
    header_blocks: list[dict] = []
    entries: list[dict] = []
    standing_blocks: list[dict] = []
    month_headings: dict[str, dict] = {}

    cur_entry: dict | None = None
    cur_month: str | None = None
    cur_month_blk: dict | None = None
    seen_first = False
    in_standing = False

    for blk in blocks:
        btype = blk.get("type", "")
        if _is_archive_pointer_block(blk):
            if not seen_first:
                header_blocks.append(blk)
            else:
                cur_entry = None
                standing_blocks.append(blk)
            continue

        mo = extract_month_heading(blk)
        if mo is not None:
            seen_first = True
            cur_entry = None
            in_standing = False
            cur_month = mo
            cur_month_blk = blk
            month_headings[mo] = blk
            continue

        edate = _match_date_for_types(blk, active_types)
        if edate is not None:
            seen_first = True
            in_standing = False
            cur_entry = {
                "date": edate,
                "month": f"{edate.year:04d}-{edate.month:02d}",
                "heading_block": blk,
                "heading_level": _entry_heading_level(blk),
                "heading_text": re.sub(r"^#+\s*", "", markdown._block_plain_text(blk).strip()).strip(),
                "blocks": [blk],
                "month_heading_block": cur_month_blk if cur_month == f"{edate.year:04d}-{edate.month:02d}" else None,
            }
            entries.append(cur_entry)
            continue

        if not seen_first:
            header_blocks.append(blk)
            continue

        if in_standing:
            standing_blocks.append(blk)
            continue

        if cur_entry is not None:
            # Undated heading at or above the entry's heading level ends the entry
            if btype in markdown.HEADING_LEVELS and markdown.HEADING_LEVELS[btype] <= cur_entry["heading_level"]:
                cur_entry = None
                in_standing = True
                standing_blocks.append(blk)
            else:
                cur_entry["blocks"].append(blk)
        else:
            standing_blocks.append(blk)

    return {
        "header_blocks": header_blocks,
        "entries": entries,
        "standing_blocks": standing_blocks,
        "month_headings": month_headings,
    }


def clip_index_line(line: str, limit: int = 160) -> tuple[str, bool]:
    if len(line) <= limit:
        return line, False
    # Never slice inside a [label](notion://...) link
    last_link_end = 0
    for m in re.finditer(r"\[[^\]]*\]\(notion://[^)]+\)", line):
        if m.end() > last_link_end:
            last_link_end = m.end()
    if last_link_end > limit - 3:
        # Keep the link intact, trim trailing text
        if last_link_end < len(line):
            return line[:last_link_end] + " ...", True
        return line, False
    cut = line.rfind(" ", last_link_end, limit - 3)
    if cut < max(last_link_end, limit // 2):
        cut = limit - 3
    return line[:cut].rstrip() + "...", True


def _fetch_newest_log_entries(
    log_id: str,
    rules: dict,
    count: int,
    *,
    inline_blocks: list[dict] | None = None,
    raise_on_error: bool = False,
) -> dict:
    """Fetch only the newest `count` entries, stopping pagination early for newest-first."""
    order = rules.get("log_order", "newest-first")
    entry_mode = rules.get("log_entry", "heading_2")

    if inline_blocks is not None:
        sec, found = markdown.slice_section_blocks(inline_blocks, "Log")
        log_blocks = sec[1:] if found else []
        seg = segment_log_blocks(log_blocks, rules)
        all_entries = seg["entries"]
        selected = all_entries[:count] if order == "newest-first" else all_entries[-count:]
        if order == "oldest-first":
            selected = list(reversed(selected))
        has_more_entries = len(all_entries) > len(selected)
        total_chars = len("\n".join(markdown.render_blocks(log_blocks, show_ids=False, max_depth=1)))
        return {
            "entries": selected,
            "has_more": has_more_entries,
            "total_known_entries": len(all_entries),
            "log_chars": total_chars,
            "fetched_full": True,
        }

    if order == "newest-first":
        collected: list[dict] = []
        cursor = None
        has_more_api = False
        while True:
            batch, has_more_api, cursor = api.fetch_children_page(
                log_id, page_size=100, start_cursor=cursor, raise_on_error=raise_on_error
            )
            collected.extend(batch)
            seg = segment_log_blocks(collected, rules)
            # We have `count` complete entries as soon as we see at least count+1 entries, or no more pages
            if len(seg["entries"]) > count or not has_more_api:
                break
        seg = segment_log_blocks(collected, rules)
        selected = seg["entries"][:count]
        has_more_entries = has_more_api or (len(seg["entries"]) > count)
        # Only estimate full log chars if we fetched the whole page (or page 1 already exceeds budget)
        fetched_chars = len("\n".join(markdown.render_blocks(collected, show_ids=False, max_depth=1)))
        log_chars = fetched_chars if (not has_more_api or fetched_chars > wiki_config.get_budget(rules, "budget_log")) else None
        return {
            "entries": selected,
            "has_more": has_more_entries,
            "total_known_entries": len(seg["entries"]),
            "log_chars": log_chars,
            "fetched_full": not has_more_api,
        }

    # oldest-first: must paginate to the end to get the newest entries
    all_blocks = api.fetch_children(log_id, raise_on_error=raise_on_error)
    seg = segment_log_blocks(all_blocks, rules)
    all_entries = seg["entries"]
    selected = list(reversed(all_entries[-count:])) if count > 0 else []
    total_chars = len("\n".join(markdown.render_blocks(all_blocks, show_ids=False, max_depth=1)))
    return {
        "entries": selected,
        "has_more": len(all_entries) > len(selected),
        "total_known_entries": len(all_entries),
        "log_chars": total_chars,
        "fetched_full": True,
    }


def _parse_entry_markdown(raw_text: str) -> tuple[dt.date, str, list[dict]]:
    """Validate and parse entry.md. Returns (entry_date, heading_text, body_blocks)."""
    lines = raw_text.splitlines()
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        print("Error: entry file is empty.", file=sys.stderr)
        sys.exit(4)
    first_line = lines[first_idx].strip()
    m = re.match(r"^##\s+(\d{4})-(\d{2})-(\d{2})\b(.*)$", first_line)
    if not m:
        print(
            "Error: entry line 1 must be `## YYYY-MM-DD — Title` (found no valid date heading).",
            file=sys.stderr,
        )
        sys.exit(4)
    try:
        edate = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        print(f"Error: invalid date in heading: {first_line}", file=sys.stderr)
        sys.exit(4)
    heading_text = first_line[3:].strip()
    body_md = "\n".join(lines[first_idx + 1 :])
    body_blocks = markdown.md_to_blocks(body_md) if body_md.strip() else []
    return edate, heading_text, body_blocks


def _make_entry_heading_block(heading_text: str, entry_type: str) -> dict:
    btype = entry_type if entry_type in ("heading_2", "heading_3", "paragraph") else "heading_2"
    return {
        "object": "block",
        "type": btype,
        btype: {"rich_text": markdown.md_to_rich_text(heading_text)},
    }


def _update_last_updated_block(blocks: list[dict], today_str: str) -> str | None:
    """Update the first 'Last updated: YYYY-MM-DD' block on the page, preserving span styling."""
    for blk in blocks:
        btype = blk.get("type", "")
        if btype not in ("paragraph", "callout", "quote"):
            continue
        raw = markdown._block_plain_text(blk)
        if not LAST_UPDATED_RE.search(raw):
            continue
        bid = api.hex32(blk.get("id", ""))
        rt_in = (blk.get(btype) or {}).get("rich_text", [])
        # Replace inside the matching rich_text span to preserve italics/bold/color styling
        replaced = False
        new_rt = []
        for sp in rt_in:
            sp_clean = markdown._clean_rt_span_for_write(sp)
            if not replaced and sp_clean.get("type") == "text":
                txt = sp_clean["text"]["content"]
                updated = LAST_UPDATED_RE.sub(rf"\g<1>{today_str}", txt, count=1)
                if updated != txt:
                    sp_clean["text"]["content"] = updated
                    replaced = True
            new_rt.append(sp_clean)
        if not replaced:
            # Date spanned multiple rich_text runs; fall back to rendered text update
            rendered = markdown.rich_text_to_str(rt_in)
            new_text = LAST_UPDATED_RE.sub(rf"\g<1>{today_str}", rendered, count=1)
            if new_text == rendered:
                return bid
            new_rt = markdown.md_to_rich_text(new_text)
        api.api_request("PATCH", f"/blocks/{bid}", {btype: {"rich_text": new_rt}})
        return bid
    return None


def _create_page_raw(parent_id: str, title: str, body_md: str = "", *, raise_on_error: bool = True) -> dict:
    blocks = markdown.md_to_blocks(body_md) if body_md else []
    payload: dict = {
        "parent": {"page_id": api.normalize_id(parent_id)},
        "properties": {"title": {"title": markdown.md_to_rich_text(title)}},
    }
    if blocks:
        payload["children"] = blocks[:100]
    res = api.api_request("POST", "/pages", payload, raise_on_error=raise_on_error)
    cid = api.hex32(res.get("id", ""))
    for offset in range(100, len(blocks), 100):
        api.api_request("PATCH", f"/blocks/{cid}/children", {"children": blocks[offset : offset + 100]}, raise_on_error=raise_on_error)
    return res
