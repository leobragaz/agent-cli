"""Wiki health assessment, page-type classification, and plain-text Index matching."""

from __future__ import annotations

import json
import re

from notion_cli import api
from notion_cli import markdown
from notion_cli import props as props_mod
from notion_cli.wiki import config as wiki_config
from notion_cli.wiki import rules as wiki_rules

SYSTEM_PAGE_TITLES = frozenset(
    {
        "index",
        "log",
        "schema",
        "archive",
        "session archive",
        "maintenance",
        "raw sources",
    }
)

FOLDER_SECTION_TITLES = frozenset(
    {
        "concepts",
        "components",
        "agents",
        "decisions",
        "runbooks",
        "sessions",
    }
)

VERSION_SERIES_RE = re.compile(r"\bv\d+(?:\.\d+)*\b", re.IGNORECASE)

STALE_EXEMPT_PAGE_TYPES = frozenset({"session", "decision", "plan", "archive"})

PAGE_TYPE_HEADER_RE = re.compile(r"(?:^|[·|]\s*)[*_`]*\btype[*_`]*\s*:\s*([^·|\n\r]+)", re.IGNORECASE)

PAGE_TYPE_TOKEN_RE = re.compile(
    r"\b(archiv(?:e|ed)|sessions?|decisions?|adrs?|plans?|concepts?|components?|runbooks?)\b",
    re.IGNORECASE,
)

PLAIN_TEXT_LINKABLE_BLOCK_TYPES = frozenset({"paragraph", "bulleted_list_item", "numbered_list_item"})


def _is_archive_title(title: str) -> bool:
    low = (title or "").strip().casefold()
    return low == "archive" or low == "session archive" or "log archive" in low or low.startswith("📜")


def _norm_page_type_token(tok: str) -> str:
    low = (tok or "").strip().casefold()
    if low.startswith("archiv"):
        return "archive"
    if low.startswith("session"):
        return "session"
    if low.startswith("decision") or low.startswith("adr"):
        return "decision"
    if low.startswith("plan"):
        return "plan"
    if low.startswith("concept"):
        return "concept"
    if low.startswith("component"):
        return "component"
    if low.startswith("runbook"):
        return "runbook"
    return low


def _classify_page_type(title: str, blocks: list[dict], *, section: str = "") -> str:
    """Classify a wiki page type from explicit header metadata, section, or title."""
    t_str = (title or "").strip()
    if _is_archive_title(t_str):
        return "archive"

    for blk in blocks[:8]:
        txt = markdown._block_plain_text(blk)
        for line in txt.splitlines():
            m = PAGE_TYPE_HEADER_RE.search(line.strip())
            if not m:
                continue
            val = re.sub(r"[*_`]+", "", m.group(1)).strip().casefold()
            if not val:
                continue
            tm = PAGE_TYPE_TOKEN_RE.search(val)
            if tm:
                return _norm_page_type_token(tm.group(1))
            return val

    sec_low = (section or "").strip().casefold()
    if sec_low:
        sm = PAGE_TYPE_TOKEN_RE.search(sec_low)
        if sm:
            return _norm_page_type_token(sm.group(1))

    t_low = t_str.casefold()
    if re.search(r"\barchiv(?:e|ed)\b", t_low):
        return "archive"
    if re.match(r"^(?:session\b|\d{4}-\d{2}-\d{2}\b)", t_low):
        return "session"
    if re.match(r"^(?:adr[-\s]?\d+|decision\b)", t_low):
        return "decision"
    if re.search(r"\bplans?\b", t_low):
        return "plan"
    return ""


def _title_body_regex(title: str) -> str:
    t = (title or "").strip()
    if not t:
        return ""
    return r"\s+".join(re.escape(p) for p in t.split())


def _is_unlinked_text_span(span: dict) -> bool:
    if not isinstance(span, dict) or span.get("type") != "text":
        return False
    if span.get("href"):
        return False
    if ((span.get("text") or {}).get("link") or {}).get("url"):
        return False
    return True


def _rt_plain_text(rt_list: list) -> str:
    parts = []
    for sp in rt_list or []:
        if not isinstance(sp, dict):
            continue
        if sp.get("type") == "text":
            parts.append(str((sp.get("text") or {}).get("content", sp.get("plain_text", ""))))
        else:
            parts.append(str(sp.get("plain_text", "")))
    return "".join(parts)


def _rt_has_page_link(rt_list: list) -> bool:
    for item in rt_list or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "mention" and (item.get("mention") or {}).get("type") == "page":
            return True
        href = item.get("href") or ((item.get("text") or {}).get("link") or {}).get("url") or ""
        if href and ("notion.so/" in href or "notion.com/" in href or href.startswith("notion://")):
            if not href.startswith("notion://db/") and not href.startswith("notion://user/"):
                return True
    return False


def _replace_slice_in_unlinked_run(
    spans: list[dict], run_start: int, run_end: int, m_start: int, m_end: int, page_id: str
) -> list[dict]:
    """Replace [m_start, m_end) in spans[run_start:run_end] with a page mention span."""
    run_texts = [
        str((spans[k].get("text") or {}).get("content", spans[k].get("plain_text", "")))
        for k in range(run_start, run_end)
    ]
    rebuilt: list[dict] = [markdown._clean_rt_span_for_write(s) for s in spans[:run_start]]
    mention_inserted = False
    offset = 0
    for idx_k, text_k in zip(range(run_start, run_end), run_texts):
        seg_start = offset
        seg_end = offset + len(text_k)
        offset = seg_end
        ann_k = markdown._norm_annotations(spans[idx_k].get("annotations"))

        if seg_end <= m_start or seg_start >= m_end:
            rebuilt.append(markdown._clean_rt_span_for_write(spans[idx_k]))
            continue

        if seg_start < m_start:
            pre_txt = text_k[: m_start - seg_start]
            pre_sp: dict = {"type": "text", "text": {"content": pre_txt}}
            if ann_k:
                pre_sp["annotations"] = ann_k
            rebuilt.append(pre_sp)

        if not mention_inserted:
            m_sp: dict = {
                "type": "mention",
                "mention": {"type": "page", "page": {"id": api.normalize_id(page_id)}},
            }
            if ann_k:
                m_sp["annotations"] = ann_k
            rebuilt.append(m_sp)
            mention_inserted = True

        if seg_end > m_end:
            suf_txt = text_k[m_end - seg_start :]
            suf_sp: dict = {"type": "text", "text": {"content": suf_txt}}
            if ann_k:
                suf_sp["annotations"] = ann_k
            rebuilt.append(suf_sp)

    rebuilt.extend(markdown._clean_rt_span_for_write(s) for s in spans[run_end:])
    return markdown._coalesce_write_rich_text(rebuilt, chunk_for_write=True)


def _replace_exact_cell_title_in_rich_text(cell: list, title: str, page_id: str) -> list[dict] | None:
    """Link a table cell iff its entire plain text equals title and it has no existing links."""
    body = _title_body_regex(title)
    if not body or not cell:
        return None
    spans = [s for s in cell if isinstance(s, dict)]
    if not spans or not all(_is_unlinked_text_span(s) for s in spans):
        return None
    joined = "".join(str((s.get("text") or {}).get("content", s.get("plain_text", ""))) for s in spans)
    m = re.fullmatch(r"\s*(" + body + r")\s*", joined, re.IGNORECASE)
    if not m:
        return None
    return _replace_slice_in_unlinked_run(spans, 0, len(spans), m.start(1), m.end(1), page_id)


def _replace_entry_start_title_in_rich_text(rt_list: list, title: str, page_id: str) -> list[dict] | None:
    """Link a list item or paragraph iff it has no page link and starts with title + EOL or separator."""
    body = _title_body_regex(title)
    if not body or not rt_list:
        return None
    spans = [s for s in rt_list if isinstance(s, dict)]
    if not spans or _rt_has_page_link(spans):
        return None
    if not _is_unlinked_text_span(spans[0]):
        return None
    run_end = 0
    while run_end < len(spans) and _is_unlinked_text_span(spans[run_end]):
        run_end += 1
    joined = "".join(str((spans[k].get("text") or {}).get("content", spans[k].get("plain_text", ""))) for k in range(run_end))
    # Title at start of entry, followed by end-of-line or separator (— – - : |)
    m = re.match(
        r"^\s*(" + body + r")(?:\s*$|\s*\r?\n|\s*[—–:|]|\s+-\s*|\s*-\s+)",
        joined,
        re.IGNORECASE,
    )
    if not m:
        return None
    # When the title reaches the end of the leading run and non-text spans follow, ensure a separator or EOL
    if m.end(1) == len(joined) and run_end < len(spans):
        return None
    return _replace_slice_in_unlinked_run(spans, 0, run_end, m.start(1), m.end(1), page_id)


def _block_own_content_sig(blk: dict) -> str:
    """Canonical signature of a block's own rich_text or table_row cells (ignoring nested children)."""
    btype = blk.get("type", "")
    data = blk.get(btype) or {}
    if btype == "table_row":
        cells = [
            markdown._coalesce_write_rich_text(c, chunk_for_write=False) if isinstance(c, list) else c
            for c in (data.get("cells") or [])
        ]
        return json.dumps({"table_row": cells}, sort_keys=True, ensure_ascii=False)
    rt_norm = markdown._coalesce_write_rich_text(data.get("rich_text") or [], chunk_for_write=False)
    return json.dumps({btype: rt_norm}, sort_keys=True, ensure_ascii=False)


def _match_plain_text_in_block(
    blk: dict, title: str, page_id: str, *, linked_in_this_run: set[str] | None = None
) -> dict | None:
    """Build a PATCH payload if blk names the entry for title under strict entry-naming rules."""
    if not isinstance(blk, dict) or blk.get("archived"):
        return None
    btype = blk.get("type", "")
    t_clean = (title or "").strip()
    if not t_clean:
        return None

    if btype == "table_row":
        allowed_ids = (linked_in_this_run or set()) | {api.hex32(page_id)}
        row_ids = set(wiki_config._extract_all_page_ids_from_blocks([blk]))
        if row_ids - allowed_ids:
            return None
        cells = (blk.get("table_row") or {}).get("cells") or []
        for c_idx, cell in enumerate(cells):
            new_cell = _replace_exact_cell_title_in_rich_text(cell, t_clean, page_id)
            if new_cell is None:
                continue
            new_cells = [
                new_cell if j == c_idx else markdown._coalesce_write_rich_text(c, chunk_for_write=True)
                for j, c in enumerate(cells)
            ]
            return {
                "block": blk,
                "block_id": api.hex32(blk.get("id", "")),
                "btype": "table_row",
                "payload": {"table_row": {"cells": new_cells}},
            }
        return None

    if btype in PLAIN_TEXT_LINKABLE_BLOCK_TYPES:
        rt_list = (blk.get(btype) or {}).get("rich_text") or []
        new_rt = _replace_entry_start_title_in_rich_text(rt_list, t_clean, page_id)
        if new_rt is not None:
            return {
                "block": blk,
                "block_id": api.hex32(blk.get("id", "")),
                "btype": btype,
                "payload": {btype: {"rich_text": new_rt}},
            }
    return None


def _find_plain_text_index_match(
    idx_blocks: list[dict],
    title: str,
    page_id: str,
    *,
    preferred_section: str = "",
    linked_in_this_run: set[str] | None = None,
) -> dict | None:
    """Locate an existing plain-text entry for title in Index blocks (table cells and entry starts only)."""
    t_clean = (title or "").strip()
    if not t_clean:
        return None
    pref_low = (preferred_section or "").strip().casefold()

    candidates: list[tuple[tuple, dict]] = []
    seq = 0

    def _walk(blocks: list[dict], cur_section: str) -> str:
        nonlocal seq
        sec = cur_section
        for blk in blocks:
            if blk.get("archived"):
                continue
            btype = blk.get("type", "")
            if btype in ("heading_1", "heading_2", "heading_3"):
                sec = markdown._block_plain_text(blk).strip()
                kids = markdown._block_children_list(blk)
                if kids:
                    _walk(kids, sec)
                continue
            in_pref = 0 if (pref_low and sec.casefold() == pref_low) else 1

            if btype == "table":
                has_hdr = bool((blk.get("table") or {}).get("has_column_header"))
                rows = markdown._block_children_list(blk)
                start_row = 1 if has_hdr else 0
                for row in rows[start_row:]:
                    m_row = _match_plain_text_in_block(row, t_clean, page_id, linked_in_this_run=linked_in_this_run)
                    if m_row is not None:
                        seq += 1
                        candidates.append(((in_pref, 0, seq), m_row))
                continue

            if btype in PLAIN_TEXT_LINKABLE_BLOCK_TYPES:
                m_blk = _match_plain_text_in_block(blk, t_clean, page_id, linked_in_this_run=linked_in_this_run)
                if m_blk is not None:
                    seq += 1
                    candidates.append(((in_pref, 1, seq), m_blk))

            kids = markdown._block_children_list(blk)
            if kids and btype not in ("table", "child_page", "child_database"):
                _walk(kids, sec)
        return sec

    _walk(idx_blocks, "")
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0])
    return candidates[0][1]


def _extract_first_sentence(blocks: list[dict]) -> str:
    for blk in blocks:
        btype = blk.get("type", "")
        if btype not in ("paragraph", "bulleted_list_item", "callout"):
            continue
        text = markdown._block_plain_text(blk).strip()
        if not text:
            continue
        low = text.casefold().lstrip("*_ ")
        if any(low.startswith(p) for p in ("type:", "maintainer:", "last updated", "status:", "sources")):
            continue
        m = re.match(r"^(.+?[.!?])(?:\s|$)", text)
        sent = m.group(1).strip() if m else text
        return sent[:140].rstrip()
    return "Wiki page."


def _collect_wiki_content_pages(landing_id: str, landing_blocks: list[dict] | None) -> list[dict]:
    """Find child content pages under landing and standard section folders."""
    if not landing_id:
        return []
    top_blocks = landing_blocks if landing_blocks is not None else api.fetch_children(landing_id, raise_on_error=True)
    pages: list[dict] = []
    seen: set[str] = set()

    for blk in top_blocks:
        if blk.get("type") != "child_page":
            continue
        cid = api.hex32(blk.get("id", ""))
        title = (blk.get("child_page") or {}).get("title", "").strip()
        low = title.casefold()
        if not cid or low in SYSTEM_PAGE_TITLES or _is_archive_title(title):
            continue
        if low in FOLDER_SECTION_TITLES or re.match(r"^\d{2}\s+", title):
            # Folder container: inspect its direct child_page children
            try:
                sub = api.fetch_children(cid, raise_on_error=True)
            except api.NotionAPIError:
                continue
            for sb in sub:
                if sb.get("type") != "child_page":
                    continue
                scid = api.hex32(sb.get("id", ""))
                stitle = (sb.get("child_page") or {}).get("title", "").strip()
                slow = stitle.casefold()
                if not scid or scid in seen or slow in SYSTEM_PAGE_TITLES or _is_archive_title(stitle):
                    continue
                seen.add(scid)
                pages.append({"id": scid, "title": stitle, "section": title})
            continue
        if cid not in seen:
            seen.add(cid)
            pages.append({"id": cid, "title": title, "section": ""})
    return pages


def _collect_archived_linked_ids(landing_id: str, landing_blocks: list[dict] | None) -> set[str]:
    """Collect page IDs already tracked on Session archive or Archive hub pages."""
    if not landing_id:
        return set()
    top_blocks = landing_blocks if landing_blocks is not None else api.fetch_children(landing_id, raise_on_error=True)
    tracked: set[str] = set()
    for blk in top_blocks:
        if blk.get("type") != "child_page":
            continue
        title = (blk.get("child_page") or {}).get("title", "").strip().casefold()
        if title in ("session archive", "archive"):
            cid = api.hex32(blk.get("id", ""))
            if not cid:
                continue
            try:
                arc_blocks = markdown._fetch_blocks_tree(cid, raise_on_error=True)
            except api.NotionAPIError:
                continue
            tracked.update(wiki_config._extract_all_page_ids_from_blocks(arc_blocks))
    return tracked


def _series_key(title: str) -> str | None:
    if not VERSION_SERIES_RE.search(title or ""):
        return None
    norm = VERSION_SERIES_RE.sub("", title)
    norm = re.sub(r"[^a-z0-9]+", " ", norm.casefold()).strip()
    return norm or None


def _page_marked_current(blocks: list[dict]) -> bool:
    for blk in blocks[:6]:
        txt = markdown._block_plain_text(blk)
        if re.search(r"status\s*:\s*current\b", txt, re.IGNORECASE):
            return True
    return False


def _line_marked_current(line: str) -> bool:
    return bool(re.search(r"\bCURRENT\b|status\s*:\s*current\b", line))


def _check_log_order_issues(entries: list[dict], log_order: str) -> list[dict]:
    issues = []
    for i in range(1, len(entries)):
        prev_d, cur_d = entries[i - 1]["date"], entries[i]["date"]
        if log_order == "newest-first" and cur_d > prev_d:
            issues.append(
                {
                    "kind": "log_out_of_order",
                    "severity": "level1",
                    "detail": f"Entry '{entries[i]['heading_text']}' ({cur_d}) sits below older entry ({prev_d})",
                }
            )
        elif log_order == "oldest-first" and cur_d < prev_d:
            issues.append(
                {
                    "kind": "log_out_of_order",
                    "severity": "level1",
                    "detail": f"Entry '{entries[i]['heading_text']}' ({cur_d}) sits below newer entry ({prev_d})",
                }
            )
    return issues


def _get_sessions_items(index_blocks: list[dict]) -> tuple[str | None, list[dict]]:
    sec, found = markdown.slice_section_blocks(index_blocks, "Sessions")
    if not found:
        return None, []
    heading_id = api.hex32(sec[0].get("id", ""))
    items = []
    for b in sec[1:]:
        if b.get("type") not in ("bulleted_list_item", "numbered_list_item", "paragraph"):
            continue
        txt = markdown._block_plain_text(b).strip()
        if not txt:
            continue
        low = txt.casefold()
        if low.startswith("archive") or "session archive" in low or "archived logs" in low:
            continue
        if re.search(r"\d{4}-\d{2}-\d{2}", txt):
            items.append(b)
    return heading_id, items


def _visible_index_line_len(line: str) -> int:
    """Measure visible character count of an Index line without counting internal notion:// URLs."""
    return len(re.sub(r"\[([^\]]+)\]\(notion://[^)]+\)", r"\1", line))


def _assess_wiki_health(
    wiki: dict,
    *,
    full_check: bool = False,
    respect_maintenance_off: bool = True,
    edited_since_map: dict[str, str] | None = None,
) -> dict:
    disc = wiki_rules.discover_local_rules(wiki, raise_on_error=True)
    rules = disc["rules"]
    result = {
        "name": wiki["name"],
        "skipped": False,
        "skip_reason": None,
        "score": 0,
        "log_chars": 0,
        "index_chars": 0,
        "last_tidy": rules.get("last_tidy", ""),
        "tidy_failed": wiki_config.get_wiki_failure_record(wiki["name"], rules),
        "issues": [],
    }
    if respect_maintenance_off and rules.get("maintenance") == "off":
        result["skipped"] = True
        result["skip_reason"] = "maintenance: off"
        return result

    issues = result["issues"]
    if result["tidy_failed"]:
        issues.append(
            {
                "kind": "tidy_failed",
                "severity": "level1",
                "detail": result["tidy_failed"].get("reason", "previous tidy failed"),
            }
        )

    b_log = wiki_config.get_budget(rules, "budget_log")
    b_idx = wiki_config.get_budget(rules, "budget_index")
    b_line = wiki_config.get_budget(rules, "budget_index_line")
    b_sess = wiki_config.get_budget(rules, "budget_sessions")
    b_page = wiki_config.get_budget(rules, "budget_page")
    b_days = wiki_config.get_budget(rules, "budget_current_days")

    # 1. Index checks
    idx_blocks = disc["index_blocks"]
    if idx_blocks is None and wiki.get("index_id"):
        idx_blocks = api.fetch_children(wiki["index_id"], raise_on_error=True)
    idx_blocks = idx_blocks or []

    index_is_inline = rules.get("index") == "inline" or (wiki.get("index_id") and wiki["index_id"] == wiki.get("log_id"))
    if index_is_inline:
        idx_sec, idx_found = markdown.slice_section_blocks(idx_blocks, "Index")
        idx_scope = idx_sec[1:] if idx_found else idx_blocks
    else:
        idx_scope = idx_blocks

    idx_lines = markdown.render_blocks(idx_scope, show_ids=False, max_depth=2, raise_on_error=True)
    idx_chars = len("\n".join(idx_lines))
    result["index_chars"] = idx_chars
    if idx_chars > b_idx:
        issues.append(
            {
                "kind": "index_over_budget",
                "severity": "level2",
                "page_id": wiki.get("index_id", ""),
                "detail": f"Index is {idx_chars:,} chars (budget {b_idx:,})",
            }
        )

    for ln in idx_lines:
        if ln.startswith("#") or ln.startswith("| ---") or not ln.strip():
            continue
        vis_len = _visible_index_line_len(ln)
        if vis_len > b_line:
            issues.append(
                {
                    "kind": "index_line_too_long",
                    "severity": "level2",
                    "page_id": wiki.get("index_id", ""),
                    "detail": f"Index line is {vis_len} chars (budget {b_line}): {ln[:80]}...",
                }
            )

    _, sess_items = _get_sessions_items(idx_scope)
    if len(sess_items) > b_sess:
        issues.append(
            {
                "kind": "sessions_over_budget",
                "severity": "level1",
                "page_id": wiki.get("index_id", ""),
                "detail": f"Index Sessions has {len(sess_items)} entries (budget {b_sess})",
            }
        )

    # 2. Log checks (never touch retired Log)
    log_mode = rules.get("log", "page")
    if log_mode != "retired" and wiki.get("log_id"):
        if log_mode == "inline" or wiki["index_id"] == wiki["log_id"]:
            lg_sec, lg_found = markdown.slice_section_blocks(idx_blocks, "Log")
            log_blocks = lg_sec[1:] if lg_found else []
        else:
            log_blocks = api.fetch_children(wiki["log_id"], raise_on_error=True)
        log_chars = len("\n".join(markdown.render_blocks(log_blocks, show_ids=False, max_depth=2, raise_on_error=True)))
        result["log_chars"] = log_chars
        if log_chars > b_log:
            note = " (inline; not auto-trimmed)" if log_mode == "inline" else ""
            issues.append(
                {
                    "kind": "log_over_budget",
                    "severity": "level1" if log_mode == "page" else "info",
                    "page_id": wiki["log_id"],
                    "detail": f"Live Log is {log_chars:,} chars (budget {b_log:,}){note}",
                }
            )
        seg = wiki_rules.segment_log_blocks(log_blocks, rules)
        issues.extend(_check_log_order_issues(seg["entries"], rules.get("log_order", "newest-first")))

    # 3. Navigation: missing Index lines + broken Index links + content page size + staleness + duplicate Current series
    expanded_idx = []
    idx_section_by_id: dict[str, str] = {}
    cur_idx_sec = ""
    for b in idx_scope:
        btype_i = b.get("type", "")
        if btype_i in ("heading_1", "heading_2", "heading_3"):
            cur_idx_sec = markdown._block_plain_text(b).strip()
        if b.get("has_children") and btype_i not in ("child_page", "child_database"):
            bc = dict(b)
            bc["children"] = markdown._fetch_blocks_tree(api.hex32(b["id"]), raise_on_error=True)
            expanded_idx.append(bc)
            for pid in wiki_config._extract_all_page_ids_from_blocks([bc]):
                idx_section_by_id.setdefault(pid, cur_idx_sec)
        else:
            expanded_idx.append(b)
            for pid in wiki_config._extract_all_page_ids_from_blocks([b]):
                idx_section_by_id.setdefault(pid, cur_idx_sec)
    linked_ids = set(wiki_config._extract_all_page_ids_from_blocks(expanded_idx))

    landing_id = disc.get("landing_id") or wiki.get("landing_id", "")
    tracked_ids = linked_ids | (_collect_archived_linked_ids(landing_id, disc.get("landing_blocks")) if landing_id and not index_is_inline else set())
    child_pages = _collect_wiki_content_pages(landing_id, disc.get("landing_blocks")) if landing_id and not index_is_inline else []
    folder_section_by_id = {cp["id"]: cp.get("section", "") for cp in child_pages}
    for cp in child_pages:
        if cp["id"] not in tracked_ids:
            issues.append(
                {
                    "kind": "missing_index_line",
                    "severity": "level1",
                    "page_id": cp["id"],
                    "detail": f"Page '{cp['title']}' ({cp['id']}) has no link in Index",
                }
            )

    skip_self = {x for x in (wiki.get("index_id"), wiki.get("log_id"), landing_id, disc.get("schema_id")) if x}
    now = wiki_config._utc_now()
    last_tidy_dt = wiki_config._parse_iso_datetime(rules.get("last_tidy", ""))
    series_current: dict[str, list[tuple[str, str]]] = {}

    # Track CURRENT markers directly on Index lines
    for ln in idx_lines:
        ids_in_ln = wiki_config.NOTION_LINK_RE.findall(ln)
        if ids_in_ln and _line_marked_current(ln):
            m_title = re.search(r"\[([^\]]+)\]\(notion://", ln)
            if m_title:
                sk = _series_key(m_title.group(1))
                if sk:
                    series_current.setdefault(sk, []).append((m_title.group(1), api.hex32(ids_in_ln[0])))

    # On incremental runs (not full_check, recent last_tidy, search map available), inspect only pages edited since last_tidy
    recently_edited: set[str] | None = None
    if not full_check and last_tidy_dt is not None and edited_since_map is not None:
        recently_edited = {
            pid for pid, ts in edited_since_map.items()
            if (p_dt := wiki_config._parse_iso_datetime(ts)) is not None and p_dt > last_tidy_dt
        }

    for lid in sorted(linked_ids - skip_self):
        if recently_edited is not None and lid not in recently_edited:
            continue
        try:
            pg = api.api_request("GET", f"/pages/{lid}", raise_on_error=True)
        except api.NotionAPIError as exc:
            if exc.status == 400 and "is a database" in (exc.message or "").lower():
                try:
                    db = api.api_request("GET", f"/databases/{lid}", raise_on_error=True)
                except api.NotionAPIError as db_exc:
                    issues.append(
                        {
                            "kind": "broken_index_link",
                            "severity": "level2",
                            "page_id": lid,
                            "detail": f"Index link {lid} failed to open as database: {db_exc.message}",
                        }
                    )
                    continue
                if db.get("archived"):
                    issues.append(
                        {
                            "kind": "broken_index_link",
                            "severity": "level2",
                            "page_id": lid,
                            "detail": f"Index database link {lid} is archived/trashed",
                        }
                    )
                continue
            issues.append(
                {
                    "kind": "broken_index_link",
                    "severity": "level2",
                    "page_id": lid,
                    "detail": f"Index link {lid} failed to open: {exc.message}",
                }
            )
            continue
        if pg.get("archived"):
            issues.append(
                {
                    "kind": "broken_index_link",
                    "severity": "level2",
                    "page_id": lid,
                    "detail": f"Index link '{props_mod.extract_title(pg)}' ({lid}) is archived/trashed",
                }
            )
            continue
        title = props_mod.extract_title(pg)
        if _is_archive_title(title):
            continue
        edited_str = pg.get("last_edited_time", "")
        edited_dt = wiki_config._parse_iso_datetime(edited_str)
        try:
            p_blocks = api.fetch_children(lid, raise_on_error=True)
        except api.NotionAPIError:
            continue
        p_chars = len("\n".join(markdown.render_blocks(p_blocks, show_ids=False, max_depth=2, raise_on_error=True)))
        if p_chars > b_page:
            issues.append(
                {
                    "kind": "page_over_budget",
                    "severity": "level3",
                    "page_id": lid,
                    "detail": f"Page '{title}' ({lid}) is {p_chars:,} chars (budget {b_page:,})",
                }
            )
        page_sec = folder_section_by_id.get(lid) or idx_section_by_id.get(lid, "")
        page_type = _classify_page_type(title, p_blocks, section=page_sec)
        is_cur = _page_marked_current(p_blocks)
        if is_cur and page_type not in STALE_EXEMPT_PAGE_TYPES and edited_dt and (now - edited_dt).days > b_days:
            issues.append(
                {
                    "kind": "current_page_stale",
                    "severity": "level3",
                    "page_id": lid,
                    "page_type": page_type or "unknown",
                    "detail": f"Page '{title}' ({lid}) marked Current but unedited for {(now - edited_dt).days} days (budget {b_days}d)",
                }
            )
        if is_cur:
            sk = _series_key(title)
            if sk:
                existing_ids = {x[1] for x in series_current.get(sk, [])}
                if lid not in existing_ids:
                    series_current.setdefault(sk, []).append((title, lid))

    for sk, items in series_current.items():
        if len(items) > 1:
            names_str = ", ".join(f"'{t}' ({i})" for t, i in items)
            issues.append(
                {
                    "kind": "duplicate_current_series",
                    "severity": "level3",
                    "page_id": items[0][1],
                    "detail": f"Multiple pages in series '{sk}' are marked Current: {names_str}",
                }
            )

    result["score"] = len(issues)
    return result


def cmd_wiki_health(args):
    wikis, _, _ = wiki_config.load_wiki_registry()
    if args.all:
        targets = wikis
        respect_off = True
    elif args.names:
        targets = [wiki_config.resolve_wiki(wikis, n) for n in args.names]
        respect_off = False
    else:
        targets = wikis
        respect_off = True

    state = wiki_config.load_tidy_state()
    last_full = wiki_config._parse_iso_datetime(state.get("last_full_check", ""))
    full_check = bool(args.full) or (last_full is None) or ((wiki_config._utc_now() - last_full).days >= 30)

    edited_map: dict[str, str] | None = None
    if not full_check:
        try:
            sr = api.api_request(
                "POST",
                "/search",
                {"page_size": 100, "sort": {"direction": "descending", "timestamp": "last_edited_time"}},
                raise_on_error=True,
            )
            edited_map = {
                api.hex32(x["id"]): x.get("last_edited_time", "")
                for x in sr.get("results", [])
                if x.get("object") == "page" and x.get("id")
            }
        except api.NotionAPIError:
            full_check = True

    reports = []
    for w in targets:
        try:
            rep = _assess_wiki_health(
                w,
                full_check=full_check,
                respect_maintenance_off=respect_off,
                edited_since_map=edited_map,
            )
        except api.NotionAPIError as exc:
            rep = {
                "name": w["name"],
                "skipped": False,
                "skip_reason": None,
                "score": 1,
                "log_chars": 0,
                "index_chars": 0,
                "last_tidy": "",
                "tidy_failed": None,
                "issues": [{"kind": "access_error", "severity": "level1", "detail": str(exc)}],
            }
        reports.append(rep)

    now_iso = wiki_config._utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    if full_check and (args.all or not args.names):
        try:
            state["last_full_check"] = now_iso
            wiki_config.save_tidy_state(state)
        except OSError:
            pass

    clean = all(r["skipped"] or not r["issues"] for r in reports)
    out = {
        "checked_at": now_iso,
        "full_check": full_check,
        "clean": clean,
        "wikis": reports,
    }
    if args.json:
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return

    for r in reports:
        if r["skipped"]:
            print(f"[SKIP] {r['name']} ({r['skip_reason']})")
            continue
        status = "OK" if not r["issues"] else f"{len(r['issues'])} issue(s)"
        print(f"[{status}] {r['name']} | log={r['log_chars']:,}c | index={r['index_chars']:,}c")
        for iss in r["issues"]:
            print(f"  - [{iss['kind']}] {iss['detail']}")
