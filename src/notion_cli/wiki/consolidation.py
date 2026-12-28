"""Wiki consolidation helpers: fact comparison and approval proposals."""

from __future__ import annotations

from pathlib import Path
import json
import re
import sys

from notion_cli import api
from notion_cli import markdown
from notion_cli.wiki import config as wiki_config

SHA_RE = re.compile(r"\b(?=[0-9a-f]{7,40}\b)(?:(?=[0-9a-f]*[0-9])(?=[0-9a-f]*[a-f])|[0-9a-f]{40})[0-9a-f]{7,40}\b")

PR_RE = re.compile(r"(?<![A-Za-z0-9_])#\d+\b")

AMOUNT_RE = re.compile(
    r"(?:(?:HK\$|US\$|USD\s*|EUR\s*|HKD\s*|GBP\s*|[$€£¥])\d[\d,]*(?:\.\d+)?(?:[kKmMbBtT]\b)?|"
    r"\b\d[\d,]*(?:\.\d+)?(?:[kKmMbBtT]\b)?\s*(?:USD|EUR|HKD|GBP|BTC|ETH|USDT)\b|"
    r"\b\d[\d,]*(?:\.\d+)?%)"
)

URL_RE = re.compile(r"(?:https?|notion)://[^\s)\]>\"'`]+")


def _load_compare_source(spec: str) -> str:
    p = Path(spec).expanduser()
    if p.is_file():
        return p.read_text(encoding="utf-8")
    hid = api.hex32(spec)
    if len(hid) == 32 and re.fullmatch(r"[0-9a-f]{32}", hid):
        blocks = markdown._fetch_blocks_tree(hid, raise_on_error=False)
        return "\n".join(markdown.render_blocks(blocks, show_ids=False, max_depth=10))
    print(f"Error: '{spec}' is neither an existing file nor a valid Notion page ID.", file=sys.stderr)
    sys.exit(1)


def _extract_facts(text: str) -> dict[str, list[str]]:
    def _uniq(seq):
        out, seen = [], set()
        for item in seq:
            clean = item.rstrip(".,;:")
            if clean and clean not in seen:
                seen.add(clean)
                out.append(clean)
        return out

    urls = _uniq(URL_RE.findall(text))
    # Strip URLs before extracting SHAs so hex page IDs inside URLs aren't double-counted as SHAs
    no_urls = URL_RE.sub(" ", text)
    shas = [s for s in _uniq(SHA_RE.findall(no_urls)) if len(s) != 32]
    prs = _uniq(PR_RE.findall(no_urls))
    dates = _uniq(wiki_config.ISO_DATE_RE.findall(no_urls))
    amounts = _uniq(AMOUNT_RE.findall(no_urls))
    return {"shas": shas, "prs": prs, "dates": dates, "amounts": amounts, "urls": urls}


def cmd_wiki_compare(args):
    old_text = _load_compare_source(args.old)
    new_text = _load_compare_source(args.new)
    old_facts = _extract_facts(old_text)
    new_facts = _extract_facts(new_text)

    missing = {}
    total_missing = 0
    for cat in ("shas", "prs", "dates", "amounts", "urls"):
        new_set = set(new_facts[cat])
        if cat == "shas":
            miss = [
                item
                for item in old_facts[cat]
                if not any(ns.startswith(item) or item.startswith(ns) for ns in new_set)
            ]
        else:
            miss = [item for item in old_facts[cat] if item not in new_set]
        missing[cat] = miss
        total_missing += len(miss)

    result = {"missing_count": total_missing, **missing}
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        if total_missing == 0:
            print("OK: no SHAs, PR numbers, dates, amounts, or URLs missing.")
        else:
            print(f"Missing {total_missing} item(s) from new text:")
            for cat in ("shas", "prs", "dates", "amounts", "urls"):
                if missing[cat]:
                    print(f"  {cat}: {', '.join(missing[cat])}")
    if total_missing > 0:
        sys.exit(1)


def cmd_wiki_proposals(args):
    cfg = wiki_config.load_wiki_config()
    approvers = {api.hex32(a) for a in cfg.get("approvers", []) if a}

    if args.page:
        maint_id = api.hex32(args.page)
    else:
        _, _, home_id = wiki_config.load_wiki_registry()
        if not home_id:
            print("Error: could not locate Wiki Home parent page; pass --page <id>.", file=sys.stderr)
            sys.exit(1)
        home_kids = api.fetch_children(home_id)
        maint_id = wiki_config._find_child_page_id(home_kids, "Maintenance")
        if not maint_id:
            if args.json:
                print("[]")
            else:
                print("No Maintenance page found below Wiki Home.")
            return

    blocks = markdown._fetch_blocks_tree(maint_id, raise_on_error=True)
    proposals = []

    def _walk_todos(blks: list[dict]):
        for b in blks:
            if b.get("type") == "to_do":
                td = b.get("to_do") or {}
                checked = bool(td.get("checked"))
                editor_id = api.hex32((b.get("last_edited_by") or {}).get("id", ""))
                approved = checked and bool(approvers) and (editor_id in approvers)
                reason = ""
                if checked and not approved:
                    reason = "checked by user not in approvers" if approvers else "no approvers configured"
                detail_lines = markdown.render_blocks(markdown._block_children_list(b), show_ids=False, max_depth=1)
                proposals.append(
                    {
                        "block_id": api.hex32(b.get("id", "")),
                        "text": markdown.rich_text_to_str(td.get("rich_text", [])),
                        "checked": checked,
                        "last_edited_by": editor_id,
                        "last_edited_time": b.get("last_edited_time", ""),
                        "approved": approved,
                        "reason": reason,
                        "details": detail_lines,
                    }
                )
            elif markdown._block_children_list(b):
                _walk_todos(markdown._block_children_list(b))

    _walk_todos(blocks)
    if args.approved:
        proposals = [p for p in proposals if p["approved"]]

    if args.json:
        print(json.dumps(proposals, indent=2, ensure_ascii=False))
        return

    if not proposals:
        print("No matching proposals.")
        return
    for p in proposals:
        mark = "APPROVED" if p["approved"] else ("CHECKED-UNAPPROVED" if p["checked"] else "OPEN")
        extra = f" ({p['reason']})" if p["reason"] else ""
        print(f"[{mark}] {p['block_id']} | {p['text']}{extra}")
