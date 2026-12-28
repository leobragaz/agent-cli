"""Wiki configuration, tidy state persistence, registry loading, and wiki resolution."""

from __future__ import annotations

from pathlib import Path
import datetime as dt
import json
import os
import re
import sys

from notion_cli import api
from notion_cli import markdown

DEFAULT_WIKI_RULES: dict[str, str] = {
    "wiki-rules": "1",
    "index": "page",
    "log": "page",
    "log_order": "newest-first",
    "log_group": "none",
    "log_entry": "heading_2",
    "log_day": "per-session",
    "maintenance": "auto",
    "last_tidy": "",
    "tidy_failed": "",
    "tidy_lock": "",
}

DEFAULT_WIKI_BUDGETS: dict[str, int] = {
    "budget_log": 30000,
    "budget_log_target": 20000,
    "budget_index": 12000,
    "budget_index_line": 200,
    "budget_sessions": 10,
    "budget_page": 15000,
    "budget_current_days": 60,
}

NOTION_LINK_RE = re.compile(r"notion://(?:db/)?([0-9a-fA-F-]{32,36})")

GENERIC_HOME_SCHEMA_MD = """# Schema

The shared conventions for every wiki in this space. Each wiki may keep a short "Local conventions" section on its own Schema or landing page.

## Page template

```plain text
# Page Title

*Type: [Concept | Component | Agent | Decision | Runbook | Session]*
*Maintainer: [Name | Shared]*
*Last updated: YYYY-MM-DD*
*Status: [Current | Stale | Deprecated]*

## Sources
- Links to raw docs, tickets, or related pages

## Body
Content.

## See also
Cross-references.
```

## Rules

- Status values are Current, Stale, or Deprecated.
- Decisions are numbered and append-only. Link superseded decisions to their replacement.
- Keep one Index line per page, 200 characters or less.
"""

ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")


def wiki_config_path() -> Path:
    return Path.home() / ".config" / "notion-cli" / "wiki.json"


def tidy_state_path() -> Path:
    return Path.home() / ".config" / "notion-cli" / "tidy-state.json"


def load_wiki_config() -> dict:
    cfg = {"registry": "", "extra": [], "approvers": []}
    p = wiki_config_path()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except (OSError, json.JSONDecodeError):
            pass
    if not isinstance(cfg.get("extra"), list):
        cfg["extra"] = []
    if not isinstance(cfg.get("approvers"), list):
        cfg["approvers"] = []
    return cfg


def save_wiki_config(cfg: dict) -> Path:
    p = wiki_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    return p


def load_tidy_state() -> dict:
    state = {"failed": {}, "last_full_check": ""}
    p = tidy_state_path()
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                state.update(data)
        except (OSError, json.JSONDecodeError):
            pass
    if not isinstance(state.get("failed"), dict):
        state["failed"] = {}
    return state


def save_tidy_state(state: dict) -> Path:
    p = tidy_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(p)
    return p


def format_failure_notice(wiki_name: str, reason: str, state_text: str) -> str:
    clean_reason = (reason or "unknown error").strip().rstrip(".")
    clean_state = (state_text or "The live page did not change.").strip()
    return "\n".join(
        [
            f"Wiki tidy failed for: {wiki_name}.",
            f"Reason: {clean_reason}.",
            f"State: {clean_state}",
            'Run it again: notion-cli wiki tidy --failed   (or reply "run it again")',
        ]
    )


def parse_tidy_failed_rule(raw_val: str) -> dict:
    """Parse tidy_failed local-rule text into structured fields."""
    text = (raw_val or "").strip()
    if not text:
        return {}
    parts = [p.strip() for p in text.split("|")]
    info = {
        "time": parts[0] if parts else "",
        "reason": parts[-1] if len(parts) > 1 else text,
        "archive_page_id": "",
        "stage": "",
        "state_text": "The live page did not change.",
    }
    reason_parts = []
    for p in parts[1:]:
        if p.startswith("archive="):
            info["archive_page_id"] = api.hex32(p[len("archive=") :])
        elif p.startswith("stage="):
            info["stage"] = p[len("stage=") :].strip()
        elif p.startswith("state="):
            info["state_text"] = p[len("state=") :].strip()
        else:
            reason_parts.append(p)
    if reason_parts:
        info["reason"] = " | ".join(reason_parts)
    return info


def get_wiki_failure_record(wiki_name: str, rules: dict | None = None) -> dict | None:
    state = load_tidy_state()
    failed = state.get("failed", {})
    local_rec = failed.get(wiki_name)
    if local_rec:
        return local_rec
    if rules and rules.get("tidy_failed"):
        parsed = parse_tidy_failed_rule(rules["tidy_failed"])
        return {
            "wiki": wiki_name,
            "time": parsed.get("time", ""),
            "reason": parsed.get("reason", rules["tidy_failed"]),
            "state_text": parsed.get("state_text", "The live page did not change."),
            "archive_page_id": parsed.get("archive_page_id", ""),
            "stage": parsed.get("stage", ""),
        }
    if "all wikis" in failed:
        return failed["all wikis"]
    return None


def _parse_iso_datetime(raw: str) -> dt.datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed
    except ValueError:
        try:
            d = dt.date.fromisoformat(s[:10])
            return dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc)
        except ValueError:
            return None


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _today_date() -> dt.date:
    return dt.date.today()


def get_budget(rules: dict, key: str) -> int:
    default = DEFAULT_WIKI_BUDGETS[key]
    raw = rules.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        val = int(str(raw).strip())
        return val if val > 0 else default
    except ValueError:
        return default


def maintenance_due_reason(rules: dict, *, log_chars: int | None = None) -> str | None:
    if rules.get("maintenance", "auto") == "off" or rules.get("log", "page") == "retired":
        return None
    reasons = []
    last_tidy = rules.get("last_tidy", "").strip()
    if last_tidy:
        parsed = _parse_iso_datetime(last_tidy)
        if parsed is not None:
            age_days = (_utc_now() - parsed).total_seconds() / 86400.0
            if age_days > 8.0:
                reasons.append(f"last_tidy is {int(age_days)} days old (>8d)")
    budget_log = get_budget(rules, "budget_log")
    if log_chars is not None and log_chars > budget_log and rules.get("log", "page") == "page":
        reasons.append(f"Log is {log_chars:,} chars (budget {budget_log:,})")
    return "; ".join(reasons) if reasons else None


def get_registry_id() -> str:
    env_reg = (os.environ.get("NOTION_WIKI_REGISTRY") or "").strip()
    if env_reg:
        return api.hex32(env_reg)
    cfg = load_wiki_config()
    reg = (cfg.get("registry") or "").strip()
    if reg:
        return api.hex32(reg)
    print(
        "Error: wiki registry is not configured. Run `notion-cli wiki use <registry-page-id>` or set NOTION_WIKI_REGISTRY.",
        file=sys.stderr,
    )
    sys.exit(1)


def _extract_id_from_rich_text(rt_list: list) -> str:
    for item in rt_list or []:
        if item.get("type") == "mention":
            mention = item.get("mention") or {}
            if mention.get("type") == "page":
                pid = (mention.get("page") or {}).get("id", "")
                if pid:
                    return api.hex32(pid)
        href = item.get("href") or ((item.get("text") or {}).get("link") or {}).get("url") or ""
        if href and ("notion.so/" in href or "notion.com/" in href or href.startswith("notion://")):
            m = api.HEX32_RE.search(href)
            if m:
                return api.hex32(m.group(1))
    rendered = markdown.rich_text_to_str(rt_list or [])
    m_n = NOTION_LINK_RE.search(rendered)
    if m_n:
        return api.hex32(m_n.group(1))
    m_h = api.HEX32_RE.search(rendered)
    if m_h:
        return api.hex32(m_h.group(1))
    return ""


def _extract_all_page_ids_from_blocks(blocks: list[dict]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(raw_id: str):
        hid = api.hex32(raw_id)
        if len(hid) == 32 and hid not in seen:
            seen.add(hid)
            found.append(hid)

    def _scan_rt(rt_list: list):
        for item in rt_list or []:
            if item.get("type") == "mention":
                mention = item.get("mention") or {}
                if mention.get("type") == "page":
                    _add((mention.get("page") or {}).get("id", ""))
            href = item.get("href") or ((item.get("text") or {}).get("link") or {}).get("url") or ""
            if href and ("notion.so/" in href or "notion.com/" in href or href.startswith("notion://")):
                if "notion://db/" in href or "notion://user/" in href:
                    continue
                m = api.HEX32_RE.search(href)
                if m:
                    _add(m.group(1))

    for blk in blocks:
        btype = blk.get("type", "")
        data = blk.get(btype) or {}
        if btype == "link_to_page" and data.get("type") == "page_id":
            _add(data.get("page_id", ""))
        elif btype == "table_row":
            for cell in data.get("cells", []):
                _scan_rt(cell)
        elif isinstance(data, dict) and "rich_text" in data:
            _scan_rt(data.get("rich_text", []))
        if blk.get("children"):
            for cid in _extract_all_page_ids_from_blocks(blk["children"]):
                _add(cid)
    return found


def load_wiki_registry(*, raise_on_error: bool = False) -> tuple[list[dict], str | None, str | None]:
    """Load wikis from the registry table + config extra list.

    Returns (wikis, registry_table_id, wiki_home_id).
    """
    reg_id = get_registry_id()
    reg_page = api.api_request("GET", f"/pages/{reg_id}", raise_on_error=raise_on_error)
    parent = reg_page.get("parent") or {}
    home_id = api.hex32(parent["page_id"]) if parent.get("type") == "page_id" and parent.get("page_id") else None

    blocks = api.fetch_children(reg_id, raise_on_error=raise_on_error)
    table_id = None
    wikis: list[dict] = []

    for blk in blocks:
        if blk.get("type") != "table":
            continue
        table_id = api.hex32(blk.get("id", ""))
        rows = api.fetch_children(table_id, raise_on_error=raise_on_error)
        if not rows:
            continue
        header_cells = [
            "".join(s.get("plain_text", "") for s in c).strip().lower()
            for c in (rows[0].get("table_row") or {}).get("cells", [])
        ]
        col_map = {name: idx for idx, name in enumerate(header_cells)}
        idx_name = col_map.get("wiki", col_map.get("name", 0))
        idx_type = col_map.get("type", 1)
        idx_scope = col_map.get("scope", 2)
        idx_maint = col_map.get("maintainer", 3)
        idx_status = col_map.get("status", 4)
        idx_index = col_map.get("index", 5)
        idx_log = col_map.get("log", 6)

        for r in rows[1:]:
            if r.get("type") != "table_row":
                continue
            cells = (r.get("table_row") or {}).get("cells", [])

            def _cell_text(ci: int) -> str:
                if ci < 0 or ci >= len(cells):
                    return ""
                return "".join(s.get("plain_text", "") for s in cells[ci]).strip()

            name = _cell_text(idx_name)
            if not name:
                continue
            index_id = _extract_id_from_rich_text(cells[idx_index]) if idx_index < len(cells) else ""
            log_id = _extract_id_from_rich_text(cells[idx_log]) if idx_log < len(cells) else ""
            landing_from_name = _extract_id_from_rich_text(cells[idx_name]) if idx_name < len(cells) else ""
            wikis.append(
                {
                    "name": name,
                    "type": _cell_text(idx_type),
                    "scope": _cell_text(idx_scope),
                    "maintainer": _cell_text(idx_maint),
                    "status": _cell_text(idx_status) or "Current",
                    "index_id": index_id,
                    "log_id": log_id,
                    "schema_id": "",
                    "landing_id": landing_from_name or (index_id if index_id and index_id == log_id else ""),
                    "source": "registry",
                    "row_id": api.hex32(r.get("id", "")),
                }
            )
        break

    cfg = load_wiki_config()
    for item in cfg.get("extra", []):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        idx_id = api.hex32(item.get("index", "")) if item.get("index") else ""
        lg_id = api.hex32(item.get("log", "")) if item.get("log") else ""
        sch_id = api.hex32(item.get("schema", "")) if item.get("schema") else ""
        land_id = api.hex32(item.get("landing", "")) if item.get("landing") else (idx_id if idx_id and idx_id == lg_id else "")
        wikis.append(
            {
                "name": str(item["name"]).strip(),
                "type": str(item.get("type", "Extra")).strip(),
                "scope": str(item.get("scope", "Private extra wiki")).strip(),
                "maintainer": str(item.get("maintainer", "")).strip(),
                "status": str(item.get("status", "Current")).strip(),
                "index_id": idx_id,
                "log_id": lg_id,
                "schema_id": sch_id,
                "landing_id": land_id,
                "source": "extra",
                "row_id": "",
            }
        )
    return wikis, table_id, home_id


def resolve_wiki(wikis: list[dict], query: str) -> dict:
    q = (query or "").strip()
    exact = [w for w in wikis if w["name"] == q]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        print(f"Ambiguous wiki name '{query}'. Candidates:", file=sys.stderr)
        for c in exact:
            print(f"  - {c['name']} ({c['type']})", file=sys.stderr)
        sys.exit(3)

    q_low = q.casefold()
    ci = [w for w in wikis if w["name"].casefold() == q_low]
    if len(ci) == 1:
        return ci[0]
    if len(ci) > 1:
        print(f"Ambiguous wiki name '{query}'. Candidates:", file=sys.stderr)
        for c in ci:
            print(f"  - {c['name']} ({c['type']})", file=sys.stderr)
        sys.exit(3)

    def _strip_wiki_suffix(s: str) -> str:
        low = s.casefold().strip()
        return low[:-5].strip() if low.endswith(" wiki") else low

    q_stripped = _strip_wiki_suffix(q)
    stripped = [w for w in wikis if _strip_wiki_suffix(w["name"]) == q_stripped]
    if len(stripped) == 1:
        return stripped[0]
    if len(stripped) > 1:
        print(f"Ambiguous wiki name '{query}'. Candidates:", file=sys.stderr)
        for c in stripped:
            print(f"  - {c['name']} ({c['type']})", file=sys.stderr)
        sys.exit(3)

    print(f"Error: wiki '{query}' not found. Run `notion-cli wiki list` to see available wikis.", file=sys.stderr)
    sys.exit(1)


def _find_child_page_id(blocks: list[dict], title: str) -> str:
    want = title.strip().casefold()
    for blk in blocks:
        if blk.get("type") == "child_page":
            t = (blk.get("child_page") or {}).get("title", "").strip().casefold()
            if t == want:
                return api.hex32(blk.get("id", ""))
    return ""
