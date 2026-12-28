"""Deterministic wiki tidy repairs, verified block copying, locking, and failure recovery."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import time

from notion_cli import api
from notion_cli import markdown
from notion_cli import props as props_mod
from notion_cli.wiki import config as wiki_config
from notion_cli.wiki import health as wiki_health
from notion_cli.wiki import rules as wiki_rules

TIDY_RETRY_WAIT_SECONDS = 60

TIDY_LOCK_TTL_SECONDS = 7200  # 2 hours

UNCOPIABLE_BLOCK_TYPES = frozenset(
    {"unsupported", "child_page", "child_database", "synced_block", "link_preview"}
)

BLOCK_COPY_ALLOWLIST: dict[str, set[str]] = {
    "paragraph": {"rich_text", "color"},
    "heading_1": {"rich_text", "color", "is_toggleable"},
    "heading_2": {"rich_text", "color", "is_toggleable"},
    "heading_3": {"rich_text", "color", "is_toggleable"},
    "bulleted_list_item": {"rich_text", "color"},
    "numbered_list_item": {"rich_text", "color"},
    "to_do": {"rich_text", "checked", "color"},
    "toggle": {"rich_text", "color"},
    "callout": {"rich_text", "icon", "color"},
    "quote": {"rich_text", "color"},
    "code": {"rich_text", "caption", "language"},
    "divider": set(),
    "table": {"table_width", "has_column_header", "has_row_header"},
    "table_row": {"cells"},
    "bookmark": {"url", "caption"},
    "equation": {"expression"},
    "link_to_page": {"type", "page_id", "database_id"},
}


class TidyLockError(RuntimeError):
    """Raised when another tidy run holds a live lock on the wiki."""


class TidyVerifyError(RuntimeError):
    """Raised when copied blocks fail count or hash verification."""


def _is_retryable_error(exc: api.NotionAPIError) -> bool:
    return bool(exc.is_network or exc.status in (429, 500, 502, 503, 504))


def _is_copiable_block(blk: dict) -> bool:
    """True iff this block AND every descendant in its tree can be safely copied."""
    btype = blk.get("type")
    if not btype or btype in UNCOPIABLE_BLOCK_TYPES:
        return False
    body = blk.get(btype)
    if not isinstance(body, dict):
        return False
    if btype in ("image", "file", "pdf", "video", "audio") and body.get("type") == "file":
        return False
    for child in markdown._block_children_list(blk):
        if not _is_copiable_block(child):
            return False
    return True


def strip_block_for_copy(blk: dict, *, for_canonical: bool = False) -> dict:
    """Allowlist rebuild of a Notion block for safe JSON copy and canonical hashing."""
    btype = blk.get("type", "")
    raw_content = markdown._prune_nulls(dict(blk.get(btype) or {}))
    allowed = BLOCK_COPY_ALLOWLIST.get(btype)
    if allowed is not None:
        content = {k: v for k, v in raw_content.items() if k in allowed}
    else:
        content = raw_content

    if for_canonical:
        if content.get("color") == "default":
            content.pop("color", None)
        if content.get("is_toggleable") is False:
            content.pop("is_toggleable", None)
        if btype == "table":
            content.setdefault("has_column_header", False)
            content.setdefault("has_row_header", False)

    chunk_out = not for_canonical
    if isinstance(content.get("rich_text"), list):
        content["rich_text"] = markdown._coalesce_write_rich_text(content["rich_text"], chunk_for_write=chunk_out)
    if isinstance(content.get("caption"), list):
        content["caption"] = markdown._coalesce_write_rich_text(content["caption"], chunk_for_write=chunk_out)
    if isinstance(content.get("cells"), list):
        content["cells"] = [
            markdown._coalesce_write_rich_text(c, chunk_for_write=chunk_out) if isinstance(c, list) else c
            for c in content["cells"]
        ]
    if btype == "link_to_page":
        for id_k in ("page_id", "database_id"):
            if id_k in content:
                content[id_k] = api.hex32(content[id_k])

    kids = [c for c in markdown._block_children_list(blk) if _is_copiable_block(c)]
    if kids:
        content["children"] = [strip_block_for_copy(c, for_canonical=for_canonical) for c in kids]
    else:
        content.pop("children", None)

    return {"object": "block", "type": btype, btype: content}


def _count_tree_blocks(blocks: list[dict]) -> int:
    return sum(1 + _count_tree_blocks(markdown._block_children_list(b)) for b in blocks)


def canonical_blocks_digest(blocks: list[dict]) -> tuple[int, str]:
    """Return (recursive_block_count, sha256) of copiable blocks in canonical form."""
    stripped = [strip_block_for_copy(b, for_canonical=True) for b in blocks if _is_copiable_block(b)]
    blob = json.dumps(stripped, sort_keys=True, ensure_ascii=False)
    return _count_tree_blocks(stripped), hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _append_blocks_deep(
    parent_id: str,
    stripped_blocks: list[dict],
    *,
    after: str | None = None,
    prepend: bool = False,
    existing_sibling_ids: set[str] | None = None,
    raise_on_error: bool = True,
) -> list[str]:
    """Append stripped blocks, handling >100 chunks and >2-level nested children.

    Filters PATCH responses against existing sibling IDs because Notion returns
    pre-existing trailing siblings after an `after`/`position: start` insert.
    """
    if existing_sibling_ids is not None:
        known_ids = set(existing_sibling_ids)
    elif after or prepend:
        known_ids = {api.hex32(b.get("id", "")) for b in api.fetch_children(parent_id, raise_on_error=raise_on_error) if b.get("id")}
    else:
        known_ids = set()

    created_top_ids: list[str] = []
    cur_after = after
    cur_prepend = prepend

    for offset in range(0, len(stripped_blocks), 100):
        raw_chunk = stripped_blocks[offset : offset + 100]
        send_chunk: list[dict] = []
        deferred_children: list[list[dict] | None] = []

        for blk in raw_chunk:
            bcopy = json.loads(json.dumps(blk))
            btype = bcopy["type"]
            body = bcopy.get(btype) or {}
            kids = body.get("children")
            # Tables must carry their table_row children inline; for other blocks with grandchildren,
            # defer nested children so Notion's 2-level create/append nesting limit never triggers.
            if kids and btype != "table":
                has_grandkids = any(
                    isinstance(k.get(k.get("type", "")), dict) and k[k["type"]].get("children")
                    for k in kids
                )
                if has_grandkids:
                    deferred_children.append(body.pop("children"))
                else:
                    deferred_children.append(None)
            else:
                deferred_children.append(None)
            send_chunk.append(bcopy)

        payload: dict = {"children": send_chunk}
        version = api.NOTION_VERSION
        if cur_prepend and offset == 0:
            version = api.NOTION_POS_VERSION
            payload["position"] = {"type": "start"}
        elif cur_after:
            payload["after"] = cur_after

        res = api.api_request("PATCH", f"/blocks/{parent_id}/children", payload, version=version, raise_on_error=raise_on_error)
        raw_res = res.get("results", [])
        added = [b for b in raw_res if api.hex32(b.get("id", "")) not in known_ids][: len(send_chunk)]
        for idx, created in enumerate(added):
            cid = api.hex32(created.get("id", ""))
            if cid:
                created_top_ids.append(cid)
                known_ids.add(cid)
                if idx < len(deferred_children) and deferred_children[idx]:
                    _append_blocks_deep(cid, deferred_children[idx], raise_on_error=raise_on_error)
        if added and (cur_after or cur_prepend):
            cur_after = added[-1].get("id")
            cur_prepend = False

    return created_top_ids


def _snapshot_child_edited_times(blk: dict) -> dict[str, str]:
    """Recursively capture {child_id_hex: last_edited_time} for every descendant block."""
    times: dict[str, str] = {}

    def _walk(nodes: list[dict]):
        for c in nodes:
            cid = api.hex32(c.get("id", ""))
            if cid:
                times[cid] = c.get("last_edited_time", "")
            _walk(markdown._block_children_list(c))

    _walk(markdown._block_children_list(blk))
    return times


def _safe_delete_block(
    block_id: str,
    expected_edited_time: str,
    *,
    child_edited_times: dict[str, str] | None = None,
) -> str:
    """Check last_edited_time on block AND all descendants before deleting.

    Returns 'deleted' | 'skipped_modified' | 'already_gone'.
    """
    bid = api.hex32(block_id)
    try:
        current = api.api_request("GET", f"/blocks/{bid}", raise_on_error=True)
    except api.NotionAPIError as exc:
        if exc.status == 404:
            return "already_gone"
        raise
    if current.get("archived"):
        return "already_gone"
    cur_edited = current.get("last_edited_time", "")
    if expected_edited_time and cur_edited and cur_edited != expected_edited_time:
        return "skipped_modified"

    # Verify nested children were not modified or added during the run
    if child_edited_times or current.get("has_children"):
        expected_kids = child_edited_times or {}
        live_kids = markdown._fetch_blocks_tree(bid, raise_on_error=True)
        live_times = _snapshot_child_edited_times({"children": live_kids})
        for cid, c_time in live_times.items():
            if cid not in expected_kids:
                return "skipped_modified"
            if expected_kids[cid] and c_time and expected_kids[cid] != c_time:
                return "skipped_modified"

    try:
        api.api_request("DELETE", f"/blocks/{bid}", raise_on_error=True)
    except api.NotionAPIError as exc:
        if exc.status == 404:
            return "already_gone"
        raise
    return "deleted"


def _write_local_rules_block(disc: dict, rules: dict[str, str]) -> str:
    """Update or create the wiki's Local conventions code block. Returns code_block_id."""
    meta = disc["meta"]
    code_text = wiki_rules.serialize_local_rules(rules, meta.get("key_order"))
    if meta.get("code_block_id"):
        cid = api.hex32(meta["code_block_id"])
        api.api_request(
            "PATCH",
            f"/blocks/{cid}",
            {"code": {"language": "plain text", "rich_text": markdown._text_spans(code_text)}},
            raise_on_error=True,
        )
        return cid

    target_page = disc.get("rules_page_id") or disc.get("schema_id") or disc.get("landing_id")
    if not target_page:
        raise api.NotionAPIError(None, "PATCH", "/blocks", "No target page for Local conventions", is_network=False)

    code_blk = {
        "object": "block",
        "type": "code",
        "code": {"language": "plain text", "rich_text": markdown._text_spans(code_text)},
    }
    if meta.get("heading_id"):
        res = api.api_request(
            "PATCH",
            f"/blocks/{target_page}/children",
            {"after": meta["heading_id"], "children": [code_blk]},
            raise_on_error=True,
        )
        added = res.get("results", [])
        cid = api.hex32(added[0]["id"]) if added else ""
    else:
        heading_blk = {
            "object": "block",
            "type": "heading_2",
            "heading_2": {"rich_text": markdown._text_spans("Local conventions")},
        }
        res = api.api_request(
            "PATCH",
            f"/blocks/{target_page}/children",
            {"children": [heading_blk, code_blk]},
            raise_on_error=True,
        )
        added = res.get("results", [])
        if len(added) >= 2:
            meta["heading_id"] = api.hex32(added[0]["id"])
            cid = api.hex32(added[1]["id"])
        else:
            cid = ""
    meta["found"] = True
    meta["code_block_id"] = cid
    return cid


def _acquire_tidy_lock(disc: dict, rules: dict[str, str]) -> str:
    """Write tidy_lock and verify via read-back. Raises TidyLockError if another run holds it."""
    existing = (rules.get("tidy_lock") or "").strip()
    now = wiki_config._utc_now()
    if existing:
        first_tok = existing.split()[0]
        ts = wiki_config._parse_iso_datetime(first_tok)
        if ts is not None:
            age = (now - ts).total_seconds()
            if age < TIDY_LOCK_TTL_SECONDS:
                raise TidyLockError(f"tidy_lock held by '{existing}' ({int(age)}s old)")

    lock_val = f"{now.strftime('%Y-%m-%dT%H:%M:%SZ')} {socket.gethostname()}-{os.getpid()}"
    rules["tidy_lock"] = lock_val
    cid = _write_local_rules_block(disc, rules)
    if cid:
        rb = api.api_request("GET", f"/blocks/{cid}", raise_on_error=True)
        rb_text = markdown._block_plain_text(rb)
        rb_lock = ""
        for ln in rb_text.splitlines():
            if ln.strip().lower().startswith("tidy_lock:"):
                rb_lock = ln.split(":", 1)[1].strip()
                break
        if rb_lock != lock_val:
            raise TidyLockError(f"tidy_lock contention: expected '{lock_val}', read '{rb_lock}'")
    return lock_val


def _release_tidy_lock(disc: dict, rules: dict[str, str]) -> None:
    if rules.get("tidy_lock"):
        rules["tidy_lock"] = ""
        try:
            _write_local_rules_block(disc, rules)
        except Exception:
            pass


def _ensure_child_hub_page(landing_id: str, title: str, intro_md: str) -> str:
    kids = api.fetch_children(landing_id, raise_on_error=True)
    existing = wiki_config._find_child_page_id(kids, title)
    if existing:
        return existing
    pg = wiki_rules._create_page_raw(landing_id, title, intro_md, raise_on_error=True)
    return api.hex32(pg["id"])


def _record_tidy_failure(
    wiki_name: str,
    reason: str,
    *,
    stage: str,
    state_text: str,
    archive_page_id: str = "",
    archive_title: str = "",
    remaining_entries: int = 0,
    archived_block_specs: list[dict] | None = None,
    disc: dict | None = None,
    rules: dict[str, str] | None = None,
) -> dict:
    now_str = wiki_config._utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {
        "wiki": wiki_name,
        "time": now_str,
        "reason": reason,
        "stage": stage,
        "state_text": state_text,
        "archive_page_id": archive_page_id,
        "archive_title": archive_title,
        "remaining_entries": remaining_entries,
        "archived_block_specs": archived_block_specs or [],
    }
    state = wiki_config.load_tidy_state()
    state["failed"][wiki_name] = rec
    wiki_config.save_tidy_state(state)

    if disc is not None and rules is not None:
        parts = [now_str]
        if archive_page_id:
            parts.append(f"archive={archive_page_id}")
        if stage:
            parts.append(f"stage={stage}")
        parts.append(f"state={state_text}")
        parts.append(reason)
        rules["tidy_failed"] = " | ".join(parts)
        try:
            _write_local_rules_block(disc, rules)
        except Exception:
            pass
    return rec


def _clear_tidy_failure(wiki_name: str, disc: dict, rules: dict[str, str]) -> None:
    state = wiki_config.load_tidy_state()
    if wiki_name in state.get("failed", {}):
        del state["failed"][wiki_name]
        wiki_config.save_tidy_state(state)
    if rules.get("tidy_failed"):
        rules["tidy_failed"] = ""


def _entries_to_archive_for_budget(
    entries: list[dict],
    header_chars: int,
    standing_chars: int,
    budget_log: int,
    target_log: int,
    *,
    log_order: str = "newest-first",
) -> tuple[list[dict], list[dict]]:
    """Select oldest entries to archive while keeping >= 5 newest entries until <= target_log."""
    entry_chars = [
        len("\n".join(markdown.render_blocks(e["blocks"], show_ids=False, max_depth=2, raise_on_error=True)))
        for e in entries
    ]
    total = header_chars + standing_chars + sum(entry_chars)
    if total <= budget_log or len(entries) <= 5:
        return [], entries

    # Identify indices sorted newest-first (respecting tie-break direction for same-day entries)
    indexed = list(enumerate(entries))
    if log_order == "oldest-first":
        by_newest = sorted(indexed, key=lambda pair: (pair[1]["date"], pair[0]), reverse=True)
    else:
        by_newest = sorted(indexed, key=lambda pair: (pair[1]["date"], -pair[0]), reverse=True)
    removable = [idx for idx, _ in reversed(by_newest[5:])]

    archive_idxs: set[int] = set()
    cur_total = total
    for idx in removable:
        if cur_total <= target_log:
            break
        archive_idxs.add(idx)
        cur_total -= entry_chars[idx]

    to_archive = [entries[i] for i in range(len(entries)) if i in archive_idxs]
    to_keep = [entries[i] for i in range(len(entries)) if i not in archive_idxs]
    return to_archive, to_keep


def _resume_verified_archive_trim(
    wiki: dict,
    rules: dict,
    archive_page_id: str,
    archived_block_specs: list[dict] | None = None,
) -> dict:
    """Finish deleting live Log blocks that are already identically verified in archive_page_id."""
    log_id = wiki["log_id"]
    arc_pg = api.api_request("GET", f"/pages/{archive_page_id}", raise_on_error=True)
    if arc_pg.get("archived") or arc_pg.get("in_trash"):
        raise TidyVerifyError(f"Archive page {archive_page_id} is archived or trashed; refusing to resume trim")

    arc_blocks = markdown._fetch_blocks_tree(archive_page_id, raise_on_error=True)
    if not arc_blocks:
        raise TidyVerifyError(f"Archive page {archive_page_id} is empty; refusing to resume trim")

    deleted = 0
    skipped_mod = 0

    if archived_block_specs:
        for spec in archived_block_specs:
            st = _safe_delete_block(
                spec["id"],
                spec.get("last_edited_time", ""),
                child_edited_times=spec.get("child_edited_times"),
            )
            if st == "deleted":
                deleted += 1
            elif st == "skipped_modified":
                skipped_mod += 1
        return {"resumed_deleted": deleted, "skipped_modified": skipped_mod}

    # Cross-machine resume: match entries and remaining blocks against archive_page_id by canonical digest
    arc_seg = wiki_rules.segment_log_blocks(arc_blocks, rules)
    arc_entry_sigs: set[tuple[int, str]] = set()
    arc_by_heading: dict[str, set[tuple[int, str]]] = {}
    for ent in arc_seg["entries"]:
        copiable = [b for b in ent["blocks"] if _is_copiable_block(b)]
        if copiable:
            arc_entry_sigs.add(canonical_blocks_digest(copiable))
            block_sigs = {canonical_blocks_digest([b]) for b in copiable}
            arc_by_heading[ent["heading_text"].casefold()] = block_sigs

    live_blocks = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
    live_seg = wiki_rules.segment_log_blocks(live_blocks, rules)
    for ent in live_seg["entries"]:
        copiable = [b for b in ent["blocks"] if _is_copiable_block(b)]
        if not copiable:
            continue
        full_match = canonical_blocks_digest(copiable) in arc_entry_sigs
        partial_match = False
        if not full_match and ent["heading_text"].casefold() in arc_by_heading:
            arc_sigs = arc_by_heading[ent["heading_text"].casefold()]
            partial_match = all(canonical_blocks_digest([b]) in arc_sigs for b in copiable)
        if full_match or partial_match:
            for blk in reversed(copiable):
                st = _safe_delete_block(
                    blk["id"],
                    blk.get("last_edited_time", ""),
                    child_edited_times=_snapshot_child_edited_times(blk),
                )
                if st == "deleted":
                    deleted += 1
                elif st == "skipped_modified":
                    skipped_mod += 1

    return {"resumed_deleted": deleted, "skipped_modified": skipped_mod}


def _run_tidy_single_wiki(wiki: dict, *, dry_run: bool = False, resume_rec: dict | None = None) -> dict:
    """Run all 6 tidy repairs on a single wiki with locking, verification, and safety checks."""
    disc = None
    rules: dict[str, str] = dict(wiki_config.DEFAULT_WIKI_RULES)
    lock_acquired = False
    live_mutated = False
    stage = "before_write"
    archive_id_in_progress = ""
    archive_title_in_progress = ""
    remaining_entries_count = 0
    pending_block_specs: list[dict] = []

    try:
        disc = wiki_rules.discover_local_rules(wiki, raise_on_error=True)
        rules = dict(disc["rules"])
        actions: list[str] = []

        if rules.get("maintenance") == "off":
            return {"name": wiki["name"], "status": "skipped", "reason": "maintenance: off", "actions": []}
        if rules.get("log") == "retired":
            return {"name": wiki["name"], "status": "skipped", "reason": "log: retired", "actions": []}

        landing_id = disc.get("landing_id") or wiki.get("landing_id", "")
        index_id = wiki.get("index_id", "")
        log_id = wiki.get("log_id", "")
        index_is_inline = rules.get("index") == "inline" or (index_id and index_id == log_id)
        log_is_inline = rules.get("log") == "inline" or (index_id and index_id == log_id)

        b_log = wiki_config.get_budget(rules, "budget_log")
        b_target = wiki_config.get_budget(rules, "budget_log_target")
        b_sess = wiki_config.get_budget(rules, "budget_sessions")
        log_order = rules.get("log_order", "newest-first")

        # Inspect current state BEFORE locking/writing so clean wikis make zero writes
        log_blocks = []
        to_archive: list[dict] = []
        misplaced_entries: list[dict] = []
        log_chars = 0

        if not log_is_inline and log_id:
            log_blocks = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
            seg = wiki_rules.segment_log_blocks(log_blocks, rules)
            header_chars = len("\n".join(markdown.render_blocks(seg["header_blocks"], show_ids=False, max_depth=2, raise_on_error=True)))
            standing_chars = len("\n".join(markdown.render_blocks(seg["standing_blocks"], show_ids=False, max_depth=2, raise_on_error=True)))
            log_chars = len("\n".join(markdown.render_blocks(log_blocks, show_ids=False, max_depth=2, raise_on_error=True)))
            to_archive, _ = _entries_to_archive_for_budget(
                seg["entries"], header_chars, standing_chars, b_log, b_target, log_order=log_order
            )
            if rules.get("log_group", "none") == "none":
                order_issues = wiki_health._check_log_order_issues(seg["entries"], log_order)
                if order_issues:
                    misplaced_entries = seg["entries"]
        elif log_is_inline and index_id:
            idx_all = disc["index_blocks"] or api.fetch_children(index_id, raise_on_error=True)
            lg_sec, lg_found = markdown.slice_section_blocks(idx_all, "Log")
            if lg_found:
                log_chars = len("\n".join(markdown.render_blocks(lg_sec[1:], show_ids=False, max_depth=2, raise_on_error=True)))
                if log_chars > b_log:
                    actions.append(f"inline Log is {log_chars:,} chars (over {b_log:,}; reported only, not trimmed)")

        # Index inspection (missing lines, >10 sessions by date, scattered archive links)
        idx_blocks = markdown._fetch_blocks_tree(index_id, raise_on_error=True) if (index_id and not index_is_inline) else []
        linked_ids = set(wiki_config._extract_all_page_ids_from_blocks(idx_blocks)) if idx_blocks else set()
        tracked_ids = linked_ids | (wiki_health._collect_archived_linked_ids(landing_id, disc.get("landing_blocks")) if landing_id and not index_is_inline else set())
        missing_pages: list[dict] = []
        if landing_id and not index_is_inline:
            for cp in wiki_health._collect_wiki_content_pages(landing_id, disc.get("landing_blocks")):
                if cp["id"] not in tracked_ids:
                    missing_pages.append(cp)

        sess_heading_id, sess_items = wiki_health._get_sessions_items(idx_blocks) if idx_blocks else (None, [])
        excess_sessions: list[dict] = []
        if len(sess_items) > b_sess:
            def _sess_date_key(pair: tuple[int, dict]) -> tuple[str, int]:
                idx_s, blk_s = pair
                m_d = wiki_config.ISO_DATE_RE.search(markdown._block_plain_text(blk_s))
                return (m_d.group(0) if m_d else "0000-00-00", -idx_s)

            ranked_s = sorted(enumerate(sess_items), key=_sess_date_key, reverse=True)
            keep_s_idxs = {idx_s for idx_s, _ in ranked_s[:b_sess]}
            excess_sessions = [sess_items[i] for i in range(len(sess_items)) if i not in keep_s_idxs]

        # Detect scattered archive link blocks on Index (only list/paragraph blocks, never tables)
        archive_hub_id = wiki_config._find_child_page_id(disc["landing_blocks"] or [], "Archive") if (landing_id and not index_is_inline and disc.get("landing_blocks") is not None) else ""
        if not archive_hub_id and landing_id and not index_is_inline:
            l_kids = api.fetch_children(landing_id, raise_on_error=True)
            disc["landing_blocks"] = l_kids
            archive_hub_id = wiki_config._find_child_page_id(l_kids, "Archive")

        scattered_archive_blocks: list[dict] = []
        for blk in idx_blocks:
            if blk.get("type") not in ("bulleted_list_item", "numbered_list_item", "paragraph", "callout"):
                continue
            if not _is_copiable_block(blk):
                continue
            txt = markdown._block_plain_text(blk)
            low = txt.casefold()
            ids_in_blk = wiki_config._extract_all_page_ids_from_blocks([blk])
            if not ids_in_blk:
                continue
            if archive_hub_id and archive_hub_id in ids_in_blk and "log archive" not in low and "session archive" not in low:
                continue
            if "log archive" in low or "session archive" in low:
                scattered_archive_blocks.append(blk)

        has_resume = bool(resume_rec and resume_rec.get("stage") == "trimming" and resume_rec.get("archive_page_id"))
        last_tidy_dt = wiki_config._parse_iso_datetime(rules.get("last_tidy", ""))
        last_tidy_fresh = last_tidy_dt is not None and ((wiki_config._utc_now() - last_tidy_dt).total_seconds() < 86400)
        needs_last_tidy = (not last_tidy_fresh) or bool(rules.get("tidy_failed")) or bool(resume_rec)

        has_repairs = bool(
            has_resume or to_archive or misplaced_entries or missing_pages or excess_sessions or scattered_archive_blocks
        )

        if not has_repairs and not needs_last_tidy:
            return {"name": wiki["name"], "status": "clean", "actions": actions}

        if dry_run:
            if has_resume:
                actions.append(f"would resume trim against archive {resume_rec['archive_page_id']}")
            if to_archive:
                kept_n = len(wiki_rules.segment_log_blocks(log_blocks, rules)["entries"]) - len(to_archive)
                actions.append(f"would archive {len(to_archive)} oldest Log entries (keeping {kept_n} newest)")
            if misplaced_entries:
                actions.append("would reorder misplaced Log entries")
            if missing_pages:
                sim_idx = json.loads(json.dumps(idx_blocks))
                sim_linked_ids: set[str] = set()
                sim_link = 0
                sim_add = 0
                ordered_missing = [
                    cp for _, cp in sorted(enumerate(missing_pages), key=lambda pair: (-len(pair[1]["title"]), pair[0]))
                ]
                for cp in ordered_missing:
                    m = wiki_health._find_plain_text_index_match(
                        sim_idx,
                        cp["title"],
                        cp["id"],
                        preferred_section=cp.get("section", ""),
                        linked_in_this_run=sim_linked_ids,
                    )
                    if m:
                        m["block"][m["btype"]].update(m["payload"][m["btype"]])
                        sim_linked_ids.add(api.hex32(cp["id"]))
                        sim_link += 1
                    else:
                        sim_add += 1
                if sim_link:
                    actions.append(f"would link {sim_link} existing plain-text Index entry(ies)")
                if sim_add:
                    actions.append(f"would add {sim_add} missing Index line(s)")
            if excess_sessions:
                actions.append(f"would move {len(excess_sessions)} older session line(s) to Session archive")
            if scattered_archive_blocks:
                actions.append(f"would consolidate {len(scattered_archive_blocks)} archive link(s) onto Archive page")
            if needs_last_tidy:
                actions.append("would update last_tidy in Local conventions")
            return {"name": wiki["name"], "status": "dry-run", "actions": actions}

        archive_id_in_progress = resume_rec.get("archive_page_id", "") if has_resume else ""
        archive_title_in_progress = resume_rec.get("archive_title", "") if has_resume else ""
        remaining_entries_count = resume_rec.get("remaining_entries", 0) if has_resume else 0
        pending_block_specs = list(resume_rec.get("archived_block_specs") or []) if has_resume else []

        _acquire_tidy_lock(disc, rules)
        lock_acquired = True
        created_archive_links: list[tuple[str, str]] = []

        # Resume incomplete verified trim first if applicable
        if has_resume and archive_id_in_progress:
            stage = "trimming"
            res_info = _resume_verified_archive_trim(
                wiki,
                rules,
                archive_id_in_progress,
                archived_block_specs=pending_block_specs or None,
            )
            actions.append(f"resumed trim from archive {archive_id_in_progress} (deleted {res_info['resumed_deleted']} block(s))")
            # Ensure pointer callout & archive hub link exist for resumed archive
            live_after_res = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
            if archive_id_in_progress not in set(wiki_config._extract_all_page_ids_from_blocks(live_after_res)):
                res_title = archive_title_in_progress
                if not res_title:
                    try:
                        res_title = props_mod.extract_title(api.api_request("GET", f"/pages/{archive_id_in_progress}", raise_on_error=True))
                    except api.NotionAPIError:
                        res_title = "Log Archive"
                ptr_block = {
                    "object": "block",
                    "type": "callout",
                    "callout": {
                        "icon": {"type": "emoji", "emoji": "📜"},
                        "rich_text": markdown.md_to_rich_text(f"Older entries archived → [{res_title}](notion://{archive_id_in_progress})"),
                    },
                }
                api.api_request("PATCH", f"/blocks/{log_id}/children", {"children": [ptr_block]}, raise_on_error=True)
                created_archive_links.append((res_title, archive_id_in_progress))
            archive_id_in_progress = ""
            archive_title_in_progress = ""
            pending_block_specs = []
            stage = "after_trim"
            # Refresh live log after resume
            live_mutated = True
            log_blocks = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
            seg = wiki_rules.segment_log_blocks(log_blocks, rules)
            header_chars = len("\n".join(markdown.render_blocks(seg["header_blocks"], show_ids=False, max_depth=2, raise_on_error=True)))
            standing_chars = len("\n".join(markdown.render_blocks(seg["standing_blocks"], show_ids=False, max_depth=2, raise_on_error=True)))
            to_archive, _ = _entries_to_archive_for_budget(
                seg["entries"], header_chars, standing_chars, b_log, b_target, log_order=log_order
            )
            misplaced_entries = seg["entries"] if (rules.get("log_group", "none") == "none" and wiki_health._check_log_order_issues(seg["entries"], log_order)) else []

        # Repair 1: Trim over-budget Log (copy -> verify count+hash -> delete with recursive last_edited_time check)
        if to_archive and not log_is_inline and log_id:
            stage = "copying"
            dates = [e["date"] for e in to_archive]
            lo_m, hi_m = f"{min(dates):%Y-%m}", f"{max(dates):%Y-%m}"
            rng = lo_m if lo_m == hi_m else f"{lo_m} to {hi_m}"
            arc_title = f"Log Archive — {rng} (snapshot {wiki_config._today_date().isoformat()})"

            if not archive_hub_id and landing_id:
                archive_hub_id = _ensure_child_hub_page(landing_id, "Archive", "Archived logs and older sessions.\n")
            arc_parent = archive_hub_id or landing_id or log_id

            source_blocks: list[dict] = []
            for ent in to_archive:
                for b in ent["blocks"]:
                    if _is_copiable_block(b):
                        source_blocks.append(b)
            if rules.get("log_group") == "month":
                archived_months = {e["month"] for e in to_archive}
                kept_months = {e["month"] for e in wiki_rules.segment_log_blocks(log_blocks, rules)["entries"] if e not in to_archive}
                empty_months = archived_months - kept_months
                month_hdr_map = {
                    m: b for m, b in wiki_rules.segment_log_blocks(log_blocks, rules)["month_headings"].items() if m in empty_months
                }
            else:
                month_hdr_map = {}

            src_count, src_sha = canonical_blocks_digest(source_blocks)
            stripped_payload = [strip_block_for_copy(b) for b in source_blocks]

            arc_pg = wiki_rules._create_page_raw(arc_parent, arc_title, "", raise_on_error=True)
            arc_id = api.hex32(arc_pg["id"])
            archive_id_in_progress = arc_id
            archive_title_in_progress = arc_title
            try:
                if stripped_payload:
                    _append_blocks_deep(arc_id, stripped_payload, raise_on_error=True)
                rb_arc = markdown._fetch_blocks_tree(arc_id, raise_on_error=True)
                arc_count, arc_sha = canonical_blocks_digest(rb_arc)
            except Exception:
                try:
                    api.api_request("PATCH", f"/pages/{arc_id}", {"archived": True}, raise_on_error=True)
                except Exception:
                    pass
                archive_id_in_progress = ""
                archive_title_in_progress = ""
                raise

            if src_count != arc_count or src_sha != arc_sha:
                try:
                    api.api_request("PATCH", f"/pages/{arc_id}", {"archived": True}, raise_on_error=True)
                except Exception:
                    pass
                archive_id_in_progress = ""
                archive_title_in_progress = ""
                raise TidyVerifyError(
                    f"archive verification mismatch (source {src_count}/{src_sha[:10]} vs archive {arc_count}/{arc_sha[:10]})"
                )

            # Verified! Delete entry body blocks BEFORE entry heading so a mid-entry crash keeps heading intact
            stage = "trimming"
            remaining_entries_count = len(to_archive)
            pending_block_specs = []
            for ent in to_archive:
                for b in reversed([x for x in ent["blocks"] if _is_copiable_block(x)]):
                    pending_block_specs.append(
                        {
                            "id": api.hex32(b["id"]),
                            "last_edited_time": b.get("last_edited_time", ""),
                            "child_edited_times": _snapshot_child_edited_times(b),
                        }
                    )
            deleted_blocks = 0
            skipped_mod = 0
            months_with_kept_blocks: set[str] = set()
            for ent in to_archive:
                if any(not _is_copiable_block(x) for x in ent["blocks"]):
                    months_with_kept_blocks.add(ent["month"])
                copiable_rev = list(reversed([x for x in ent["blocks"] if _is_copiable_block(x)]))
                for b in copiable_rev:
                    bid_hex = api.hex32(b["id"])
                    st = _safe_delete_block(
                        bid_hex,
                        b.get("last_edited_time", ""),
                        child_edited_times=_snapshot_child_edited_times(b),
                    )
                    if st == "deleted":
                        deleted_blocks += 1
                        live_mutated = True
                    elif st == "skipped_modified":
                        skipped_mod += 1
                        months_with_kept_blocks.add(ent["month"])
                    pending_block_specs = [s for s in pending_block_specs if s["id"] != bid_hex]
                remaining_entries_count -= 1
            for m_key, mblk in month_hdr_map.items():
                if m_key not in months_with_kept_blocks:
                    _safe_delete_block(mblk["id"], mblk.get("last_edited_time", ""))

            # Append pointer callout on Log
            ptr_block = {
                "object": "block",
                "type": "callout",
                "callout": {
                    "icon": {"type": "emoji", "emoji": "📜"},
                    "rich_text": markdown.md_to_rich_text(f"Older entries archived → [{arc_title}](notion://{arc_id})"),
                },
            }
            api.api_request("PATCH", f"/blocks/{log_id}/children", {"children": [ptr_block]}, raise_on_error=True)
            live_mutated = True
            created_archive_links.append((arc_title, arc_id))
            note_skip = f", skipped {skipped_mod} modified" if skipped_mod else ""
            actions.append(f"archived {len(to_archive)} Log entries ({deleted_blocks} blocks deleted{note_skip}) -> {arc_title}")
            archive_id_in_progress = ""
            archive_title_in_progress = ""
            pending_block_specs = []
            stage = "after_trim"

            # Re-fetch live Log for Repair 2 check
            log_blocks = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
            seg = wiki_rules.segment_log_blocks(log_blocks, rules)
            misplaced_entries = seg["entries"] if (rules.get("log_group", "none") == "none" and wiki_health._check_log_order_issues(seg["entries"], log_order)) else []

        # Repair 2: Move misplaced Log entries to their correct chronological position
        if misplaced_entries and not log_is_inline and log_id:
            order = log_order
            moved_count = 0
            for _ in range(len(misplaced_entries) + 2):
                cur_blocks = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
                cur_seg = wiki_rules.segment_log_blocks(cur_blocks, rules)
                ents = cur_seg["entries"]
                bad_idx = None
                for i in range(1, len(ents)):
                    if (order == "newest-first" and ents[i]["date"] > ents[i - 1]["date"]) or (
                        order == "oldest-first" and ents[i]["date"] < ents[i - 1]["date"]
                    ):
                        bad_idx = i
                        break
                if bad_idx is None:
                    break
                bad_ent = ents[bad_idx]
                # Do not partially move an entry containing uncopiable blocks
                if any(not _is_copiable_block(b) for b in bad_ent["blocks"]):
                    break
                copiable = list(bad_ent["blocks"])
                if not copiable:
                    break
                target_idx = 0
                for j in range(bad_idx):
                    if (order == "newest-first" and ents[j]["date"] >= bad_ent["date"]) or (
                        order == "oldest-first" and ents[j]["date"] <= bad_ent["date"]
                    ):
                        target_idx = j + 1
                if target_idx == 0:
                    first_id = api.hex32(ents[0]["heading_block"]["id"])
                    pos_in_page = next((k for k, b in enumerate(cur_blocks) if api.hex32(b["id"]) == first_id), 0)
                    anchor = api.hex32(cur_blocks[pos_in_page - 1]["id"]) if pos_in_page > 0 else None
                    prepend_flag = pos_in_page == 0
                else:
                    anchor = api.hex32(ents[target_idx - 1]["blocks"][-1]["id"])
                    prepend_flag = False

                src_cnt, src_sha = canonical_blocks_digest(copiable)
                stripped = [strip_block_for_copy(b) for b in copiable]
                cur_existing_ids = {api.hex32(b.get("id", "")) for b in cur_blocks if b.get("id")}
                new_ids = _append_blocks_deep(
                    log_id,
                    stripped,
                    after=anchor,
                    prepend=prepend_flag,
                    existing_sibling_ids=cur_existing_ids,
                    raise_on_error=True,
                )
                live_mutated = True
                # Verify newly created blocks before deleting originals
                rb_all = markdown._fetch_blocks_tree(log_id, raise_on_error=True)
                rb_map = {api.hex32(b["id"]): b for b in rb_all}
                rb_new = [rb_map[nid] for nid in new_ids if nid in rb_map]
                new_cnt, new_sha = canonical_blocks_digest(rb_new)
                if new_cnt != src_cnt or new_sha != src_sha:
                    for nid in new_ids:
                        if nid not in cur_existing_ids:
                            try:
                                api.api_request("DELETE", f"/blocks/{nid}", raise_on_error=True)
                            except Exception:
                                pass
                    raise TidyVerifyError(f"reorder verification mismatch for '{bad_ent['heading_text']}'")
                # Delete originals in reverse order (body first, heading last)
                hit_modified = False
                for b in reversed(copiable):
                    st = _safe_delete_block(
                        b["id"],
                        b.get("last_edited_time", ""),
                        child_edited_times=_snapshot_child_edited_times(b),
                    )
                    if st == "skipped_modified":
                        hit_modified = True
                moved_count += 1
                if hit_modified:
                    break
            if moved_count:
                actions.append(f"reordered {moved_count} misplaced Log entry(ies)")

        # Repair 3: Link existing plain-text titles in Index (table cells included) or add missing Index lines
        if missing_pages and index_id and not index_is_inline:
            linked_existing = 0
            added_missing = 0
            linked_in_this_run: set[str] = set()
            cur_idx = None
            # Match longer titles first so "Vault Recovery" wins before shorter prefix "Vault"
            ordered_missing = [
                cp for _, cp in sorted(enumerate(missing_pages), key=lambda pair: (-len(pair[1]["title"]), pair[0]))
            ]
            for cp in ordered_missing:
                match = wiki_health._find_plain_text_index_match(
                    idx_blocks,
                    cp["title"],
                    cp["id"],
                    preferred_section=cp.get("section", ""),
                    linked_in_this_run=linked_in_this_run,
                )
                if match and match.get("block_id"):
                    bid_m = match["block_id"]
                    btype_m = match["btype"]
                    cached_blk = match["block"]
                    patch_payload = match["payload"]
                    already_linked_by_other = False

                    # Re-read the target block immediately before PATCH so concurrent edits are never overwritten
                    try:
                        live_blk = api.api_request("GET", f"/blocks/{bid_m}", raise_on_error=True)
                    except api.NotionAPIError as exc:
                        if exc.status == 404:
                            live_blk = None
                        else:
                            raise

                    if live_blk is None or live_blk.get("archived") or live_blk.get("type") != btype_m:
                        cached_blk["archived"] = True
                        patch_payload = None
                    else:
                        live_time = live_blk.get("last_edited_time", "")
                        cached_time = cached_blk.get("last_edited_time", "")
                        if live_time != cached_time or wiki_health._block_own_content_sig(live_blk) != wiki_health._block_own_content_sig(cached_blk):
                            cached_blk[btype_m] = live_blk.get(btype_m, cached_blk.get(btype_m))
                            cached_blk["last_edited_time"] = live_time
                            if api.hex32(cp["id"]) in wiki_config._extract_all_page_ids_from_blocks([live_blk]):
                                already_linked_by_other = True
                                patch_payload = None
                            else:
                                rebuilt = wiki_health._match_plain_text_in_block(
                                    live_blk,
                                    cp["title"],
                                    cp["id"],
                                    linked_in_this_run=linked_in_this_run,
                                )
                                patch_payload = rebuilt["payload"] if rebuilt is not None else None

                    if already_linked_by_other:
                        linked_in_this_run.add(api.hex32(cp["id"]))
                        continue

                    if patch_payload is not None:
                        updated_blk = api.api_request(
                            "PATCH", f"/blocks/{bid_m}", patch_payload, raise_on_error=True
                        )
                        cached_blk[btype_m] = (
                            updated_blk.get(btype_m)
                            if isinstance(updated_blk, dict) and updated_blk.get(btype_m)
                            else patch_payload[btype_m]
                        )
                        if isinstance(updated_blk, dict) and updated_blk.get("last_edited_time"):
                            cached_blk["last_edited_time"] = updated_blk["last_edited_time"]
                        linked_in_this_run.add(api.hex32(cp["id"]))
                        live_mutated = True
                        linked_existing += 1
                        continue

                if cur_idx is None:
                    cur_idx = api.fetch_children(index_id, raise_on_error=True)
                try:
                    p_blocks = api.fetch_children(cp["id"], raise_on_error=True)
                    summary = wiki_health._extract_first_sentence(p_blocks)
                except api.NotionAPIError:
                    summary = "Wiki page."
                safe_title = cp["title"][:90].rstrip()
                max_sum = max(20, 190 - len(safe_title) - 6)
                if len(summary) > max_sum:
                    summary = summary[: max_sum - 3].rstrip() + "..."
                line_md = f"- [{safe_title}](notion://{cp['id']}) — {summary}"
                new_blk = markdown.md_to_blocks(line_md)[0]
                anchor = None
                if cp.get("section"):
                    sec_blocks, found = markdown.slice_section_blocks(cur_idx, cp["section"])
                    if found and sec_blocks:
                        anchor = api.hex32(sec_blocks[-1]["id"])
                if anchor is None:
                    sess_sec, sess_found = markdown.slice_section_blocks(cur_idx, "Sessions")
                    if sess_found and sess_sec:
                        s_id = api.hex32(sess_sec[0]["id"])
                        s_pos = next((i for i, b in enumerate(cur_idx) if api.hex32(b["id"]) == s_id), 0)
                        if s_pos > 0:
                            anchor = api.hex32(cur_idx[s_pos - 1]["id"])
                payload: dict = {"children": [new_blk]}
                if anchor:
                    payload["after"] = anchor
                api.api_request("PATCH", f"/blocks/{index_id}/children", payload, raise_on_error=True)
                live_mutated = True
                added_missing += 1
                cur_idx = api.fetch_children(index_id, raise_on_error=True)
            if linked_existing:
                actions.append(f"linked {linked_existing} existing plain-text Index entry(ies)")
            if added_missing:
                actions.append(f"added {added_missing} missing Index line(s)")

        # Repair 4: Move older session lines (>10) from Index to "Session archive"
        if excess_sessions and index_id and landing_id and not index_is_inline:
            sess_arc_id = _ensure_child_hub_page(landing_id, "Session archive", "Older session records moved from Index.\n")
            copiable_sess = [b for b in excess_sessions if _is_copiable_block(b)]
            if copiable_sess:
                existing_arc_blocks = markdown._fetch_blocks_tree(sess_arc_id, raise_on_error=True)
                existing_s_ids = {api.hex32(b["id"]) for b in existing_arc_blocks if b.get("id")}
                already_archived_targets = set(wiki_config._extract_all_page_ids_from_blocks(existing_arc_blocks))
                to_append_sess = []
                for b in copiable_sess:
                    b_targets = wiki_config._extract_all_page_ids_from_blocks([b])
                    if b_targets and all(t in already_archived_targets for t in b_targets):
                        continue
                    to_append_sess.append(b)
                if to_append_sess:
                    src_cnt, src_sha = canonical_blocks_digest(to_append_sess)
                    stripped_s = [strip_block_for_copy(b) for b in to_append_sess]
                    created_s = _append_blocks_deep(sess_arc_id, stripped_s, existing_sibling_ids=existing_s_ids, raise_on_error=True)
                    rb_s_all = markdown._fetch_blocks_tree(sess_arc_id, raise_on_error=True)
                    rb_s_map = {api.hex32(b["id"]): b for b in rb_s_all}
                    rb_s_new = [rb_s_map[nid] for nid in created_s if nid in rb_s_map]
                    new_cnt, new_sha = canonical_blocks_digest(rb_s_new)
                    if new_cnt != src_cnt or new_sha != src_sha:
                        for nid in created_s:
                            if nid not in existing_s_ids:
                                try:
                                    api.api_request("DELETE", f"/blocks/{nid}", raise_on_error=True)
                                except Exception:
                                    pass
                        raise TidyVerifyError("Session archive verification mismatch")
                for b in copiable_sess:
                    st = _safe_delete_block(
                        b["id"],
                        b.get("last_edited_time", ""),
                        child_edited_times=_snapshot_child_edited_times(b),
                    )
                    if st == "deleted":
                        live_mutated = True
                created_archive_links.append(("Session archive", sess_arc_id))
                actions.append(f"moved {len(copiable_sess)} older session line(s) to Session archive")

        # Repair 5: Put all archive links on one "Archive" page, with one link in Index
        if (scattered_archive_blocks or created_archive_links) and index_id and landing_id and not index_is_inline:
            if not archive_hub_id:
                archive_hub_id = _ensure_child_hub_page(landing_id, "Archive", "Archived logs and older sessions.\n")
            hub_blocks = markdown._fetch_blocks_tree(archive_hub_id, raise_on_error=True)
            existing_hub_targets = set(wiki_config._extract_all_page_ids_from_blocks(hub_blocks))
            existing_hub_block_ids = {api.hex32(b["id"]) for b in hub_blocks if b.get("id")}

            for blk in scattered_archive_blocks:
                if not _is_copiable_block(blk):
                    continue
                t_ids = wiki_config._extract_all_page_ids_from_blocks([blk])
                if not all(t in existing_hub_targets for t in t_ids):
                    src_cnt, src_sha = canonical_blocks_digest([blk])
                    new_ids = _append_blocks_deep(
                        archive_hub_id,
                        [strip_block_for_copy(blk)],
                        existing_sibling_ids=existing_hub_block_ids,
                        raise_on_error=True,
                    )
                    rb_h = {api.hex32(b["id"]): b for b in markdown._fetch_blocks_tree(archive_hub_id, raise_on_error=True)}
                    rb_n = [rb_h[nid] for nid in new_ids if nid in rb_h]
                    if canonical_blocks_digest(rb_n) != (src_cnt, src_sha):
                        for nid in new_ids:
                            if nid not in existing_hub_block_ids:
                                try:
                                    api.api_request("DELETE", f"/blocks/{nid}", raise_on_error=True)
                                except Exception:
                                    pass
                        raise TidyVerifyError("Archive hub link copy verification mismatch")
                    existing_hub_targets.update(t_ids)
                    existing_hub_block_ids.update(new_ids)
                st = _safe_delete_block(
                    blk["id"],
                    blk.get("last_edited_time", ""),
                    child_edited_times=_snapshot_child_edited_times(blk),
                )
                if st == "deleted":
                    live_mutated = True

            for title_l, tid_l in created_archive_links:
                if tid_l not in existing_hub_targets:
                    link_blk = markdown.md_to_blocks(f"- [{title_l}](notion://{tid_l})")[0]
                    api.api_request("PATCH", f"/blocks/{archive_hub_id}/children", {"children": [link_blk]}, raise_on_error=True)
                    existing_hub_targets.add(tid_l)

            # Ensure Index has one link to Archive hub (under ## Archive so it never lands inside ## Sessions)
            cur_idx_after = markdown._fetch_blocks_tree(index_id, raise_on_error=True)
            if archive_hub_id not in set(wiki_config._extract_all_page_ids_from_blocks(cur_idx_after)):
                arc_sec, arc_found = markdown.slice_section_blocks(cur_idx_after, "Archive")
                hub_line = markdown.md_to_blocks(f"- [Archive](notion://{archive_hub_id}) — Archived logs and older sessions")[0]
                if arc_found and arc_sec:
                    api.api_request("PATCH", f"/blocks/{index_id}/children", {"after": api.hex32(arc_sec[-1]["id"]), "children": [hub_line]}, raise_on_error=True)
                else:
                    arc_heading = {"object": "block", "type": "heading_2", "heading_2": {"rich_text": markdown._text_spans("Archive")}}
                    api.api_request("PATCH", f"/blocks/{index_id}/children", {"children": [arc_heading, hub_line]}, raise_on_error=True)
                live_mutated = True
            actions.append("consolidated archive links onto Archive page")

        # Repair 6: Write last_tidy and clear any previous failure record
        rules["last_tidy"] = wiki_config._utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
        _clear_tidy_failure(wiki["name"], disc, rules)
        rules["tidy_lock"] = ""
        _write_local_rules_block(disc, rules)
        lock_acquired = False
        return {"name": wiki["name"], "status": "tidied", "actions": actions or ["updated last_tidy"]}

    except TidyLockError as exc:
        reason = str(exc)
        if not dry_run:
            _record_tidy_failure(
                wiki["name"],
                reason,
                stage="before_write",
                state_text="The live page did not change.",
            )
        return {
            "name": wiki["name"],
            "status": "failed",
            "reason": reason,
            "state_text": "The live page did not change.",
            "notice": wiki_config.format_failure_notice(wiki["name"], reason, "The live page did not change."),
        }
    except (api.NotionAPIError, TidyVerifyError, Exception) as exc:
        reason = str(exc)
        if stage == "trimming" and archive_id_in_progress:
            n_rem = max(remaining_entries_count, 1)
            state_text = f"The archive copy is complete. {n_rem} old entries are still on the live page."
        elif live_mutated:
            state_text = "Some earlier repairs completed before the failure; check the wiki and run tidy again."
        else:
            state_text = "The live page did not change."
        if lock_acquired:
            rules["tidy_lock"] = ""
            lock_acquired = False
        if not dry_run:
            _record_tidy_failure(
                wiki["name"],
                reason,
                stage=stage,
                state_text=state_text,
                archive_page_id=archive_id_in_progress,
                archive_title=archive_title_in_progress,
                remaining_entries=remaining_entries_count,
                archived_block_specs=pending_block_specs,
                disc=disc,
                rules=rules if disc is not None else None,
            )
        return {
            "name": wiki["name"],
            "status": "failed",
            "reason": reason,
            "state_text": state_text,
            "notice": wiki_config.format_failure_notice(wiki["name"], reason, state_text),
        }
    finally:
        if lock_acquired and disc is not None:
            _release_tidy_lock(disc, rules)


def _run_with_one_retry(fn):
    try:
        return fn()
    except api.NotionAPIError as exc:
        if _is_retryable_error(exc):
            if TIDY_RETRY_WAIT_SECONDS > 0:
                time.sleep(TIDY_RETRY_WAIT_SECONDS)
            return fn()
        raise


def cmd_wiki_tidy(args):
    # Load registry with one retry after 60s if Notion is unreachable
    try:
        wikis, _, _ = _run_with_one_retry(lambda: wiki_config.load_wiki_registry(raise_on_error=True))
    except api.NotionAPIError as exc:
        reason = str(exc)
        state_text = "The live page did not change."
        _record_tidy_failure("all wikis", reason, stage="before_write", state_text=state_text)
        notice = wiki_config.format_failure_notice("all wikis", reason, state_text)
        print(notice, file=sys.stderr)
        sys.exit(6)

    state = wiki_config.load_tidy_state()
    local_failed = dict(state.get("failed", {}))
    had_global_outage = "all wikis" in local_failed

    targets: list[tuple[dict, dict | None]] = []
    if args.failed:
        if had_global_outage:
            # Global outage recorded earlier: retry all wikis and clear "all wikis" only if all pass
            targets = [(w, local_failed.get(w["name"])) for w in wikis]
        else:
            seen_names: set[str] = set()
            for w in wikis:
                rec = local_failed.get(w["name"])
                if rec is None:
                    try:
                        disc = wiki_rules.discover_local_rules(w, raise_on_error=True)
                        if disc["rules"].get("tidy_failed"):
                            rec = wiki_config.get_wiki_failure_record(w["name"], disc["rules"])
                    except api.NotionAPIError:
                        rec = None
                if rec is not None and w["name"] not in seen_names:
                    seen_names.add(w["name"])
                    targets.append((w, rec))
        if not targets:
            print("No failed wikis to retry.")
            return
    elif args.all:
        targets = [(w, local_failed.get(w["name"])) for w in wikis]
    elif args.name:
        w = wiki_config.resolve_wiki(wikis, args.name)
        targets = [(w, local_failed.get(w["name"]))]
    else:
        print("Error: specify a wiki name, --all, or --failed.", file=sys.stderr)
        sys.exit(2)

    results = []
    any_failed = False

    for w, resume_rec in targets:
        def _attempt(wiki_obj=w, rrec=resume_rec):
            # Reload latest recorded failure on retry so a mid-trim retry resumes the SAME archive page
            fresh_rec = wiki_config.load_tidy_state().get("failed", {}).get(wiki_obj["name"]) or rrec
            res = _run_tidy_single_wiki(wiki_obj, dry_run=args.dry_run, resume_rec=fresh_rec)
            # If failed due to retryable API error, raise so outer retry wrapper waits 60s and retries once
            if res["status"] == "failed" and any(
                tok in res.get("reason", "") for tok in ("Network error", "(429)", "(500)", "(502)", "(503)", "(504)")
            ):
                raise api.NotionAPIError(503, "TIDY", wiki_obj["name"], res["reason"], is_network=("Network error" in res.get("reason", "")))
            return res

        try:
            res = _run_with_one_retry(_attempt)
        except api.NotionAPIError as exc:
            st_now = wiki_config.load_tidy_state().get("failed", {}).get(w["name"], {})
            reason_fb = st_now.get("reason") or str(exc)
            state_fb = st_now.get("state_text") or "The live page did not change."
            if not st_now and not args.dry_run:
                _record_tidy_failure(w["name"], reason_fb, stage="before_write", state_text=state_fb)
            res = {
                "name": w["name"],
                "status": "failed",
                "reason": reason_fb,
                "state_text": state_fb,
                "notice": wiki_config.format_failure_notice(w["name"], reason_fb, state_fb),
            }

        results.append(res)
        if res["status"] == "failed":
            any_failed = True

    if had_global_outage and not any_failed and not args.dry_run and (args.all or args.failed):
        st_final = wiki_config.load_tidy_state()
        if "all wikis" in st_final.get("failed", {}):
            del st_final["failed"]["all wikis"]
            wiki_config.save_tidy_state(st_final)

    if args.json:
        print(json.dumps({"failed": any_failed, "results": results}, indent=2, ensure_ascii=False))
    else:
        for r in results:
            if r["status"] == "failed":
                print(r["notice"])
                print()
            elif r["status"] == "skipped":
                print(f"[SKIP] {r['name']}: {r.get('reason', '')}")
            else:
                detail = "; ".join(r.get("actions", [])) or "no changes"
                print(f"[{r['status'].upper()}] {r['name']}: {detail}")

    if any_failed:
        sys.exit(6)
