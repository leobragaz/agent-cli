"""Notion page/database property extraction, user lookup, and verified comments."""

from __future__ import annotations

from pathlib import Path
import re
import sys

from notion_cli import api
from notion_cli import markdown

_USERS_CACHE: list[dict] | None = None


def extract_title(obj: dict) -> str:
    if obj.get("object") == "database":
        return markdown.rich_text_to_str(obj.get("title", [])) or "(untitled db)"
    props = obj.get("properties", {})
    for prop in props.values():
        if prop.get("type") == "title":
            return markdown.rich_text_to_str(prop.get("title", [])) or "(untitled)"
    return "(untitled)"


def extract_prop_value(prop: dict) -> str:
    t = prop.get("type")
    if t == "title":
        return markdown.rich_text_to_str(prop.get("title", []))
    if t == "rich_text":
        return markdown.rich_text_to_str(prop.get("rich_text", []))
    if t == "number":
        v = prop.get("number")
        return "" if v is None else str(v)
    if t == "select":
        s = prop.get("select")
        return s.get("name", "") if s else ""
    if t == "status":
        s = prop.get("status")
        return s.get("name", "") if s else ""
    if t == "multi_select":
        return ", ".join(x.get("name", "") for x in prop.get("multi_select", []))
    if t == "checkbox":
        return "true" if prop.get("checkbox") else "false"
    if t == "date":
        d = prop.get("date")
        if not d:
            return ""
        return f"{d.get('start', '')}..{d['end']}" if d.get("end") else d.get("start", "")
    if t in ("url", "email", "phone_number"):
        return prop.get(t) or ""
    if t in ("created_time", "last_edited_time"):
        return prop.get(t) or ""
    if t == "people":
        return ", ".join(p.get("name", p.get("id", "")) for p in prop.get("people", []))
    if t == "relation":
        return ", ".join(r.get("id", "") for r in prop.get("relation", []))
    if t == "unique_id":
        u = prop.get("unique_id") or {}
        num = u.get("number")
        if num is None:
            return ""
        pref = u.get("prefix")
        return f"{pref}-{num}" if pref else str(num)
    if t == "formula":
        f = prop.get("formula") or {}
        ft = f.get("type")
        if ft in ("string", "number", "boolean"):
            v = f.get(ft)
            return "" if v is None else str(v)
        if ft == "date" and f.get("date"):
            return f["date"].get("start", "")
    if t == "files":
        urls = []
        for fi in prop.get("files", []):
            ft = fi.get("type")
            u = (fi.get(ft) or {}).get("url") if ft else None
            if u:
                urls.append(u)
        return ", ".join(urls)
    return ""


def extract_prop_structured(prop: dict):
    t = prop.get("type")
    if t == "title":
        return markdown.rich_text_to_str(prop.get("title", []))
    if t == "rich_text":
        return markdown.rich_text_to_str(prop.get("rich_text", []))
    if t == "number":
        return prop.get("number")
    if t in ("select", "status"):
        s = prop.get(t)
        return s.get("name") if s else None
    if t == "multi_select":
        return [x.get("name", "") for x in prop.get("multi_select", [])]
    if t == "checkbox":
        return bool(prop.get("checkbox"))
    if t == "date":
        return prop.get("date")
    if t in ("url", "email", "phone_number", "created_time", "last_edited_time"):
        return prop.get(t)
    if t == "people":
        return [
            {"id": p.get("id", ""), "name": p.get("name", ""), "email": (p.get("person") or {}).get("email")}
            for p in prop.get("people", [])
        ]
    if t == "relation":
        return [api.hex32(r.get("id", "")) for r in prop.get("relation", []) if r.get("id")]
    return extract_prop_value(prop)


def simplify_props(props: dict) -> dict:
    return {k: extract_prop_structured(v) for k, v in (props or {}).items()}


def fetch_users() -> list[dict]:
    global _USERS_CACHE
    if _USERS_CACHE is not None:
        return _USERS_CACHE
    users: list[dict] = []
    cursor = None
    while True:
        qs = "?page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        res = api.api_request("GET", f"/users{qs}")
        users.extend(res.get("results", []))
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    _USERS_CACHE = users
    return users


def resolve_user_id(spec: str) -> str:
    s = spec.strip().lstrip("@")
    if re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}", s):
        return api.normalize_id(s)
    low = s.lower()
    users = fetch_users()
    exact = []
    partial = []
    for u in users:
        uid = u.get("id", "")
        name = (u.get("name") or "").lower()
        email = ((u.get("person") or {}).get("email") or "").lower()
        if low in (name, email) or (email and low == email.split("@", 1)[0]):
            exact.append(uid)
        elif low in name or (email and low in email):
            partial.append(uid)
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        print(f"Error: ambiguous user '{spec}' matched {len(exact)} users; pass user UUID.", file=sys.stderr)
        sys.exit(1)
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        # Prefer person over bot on partial match
        person_matches = [
            u.get("id", "")
            for u in users
            if u.get("id") in partial and u.get("type") == "person"
        ]
        if len(person_matches) == 1:
            return person_matches[0]
        print(f"Error: ambiguous user '{spec}' matched multiple users; run `notion-cli users` for UUID.", file=sys.stderr)
        sys.exit(1)
    print(f"Error: user '{spec}' not found in Notion workspace; run `notion-cli users`.", file=sys.stderr)
    sys.exit(1)


def coerce_prop_input(prop_name: str, val, prop_meta: dict) -> dict:
    """Coerce an ergonomic Python/CLI value into a Notion property PATCH/POST object."""
    ptype = prop_meta.get("type")
    if isinstance(val, dict) and ptype in val:
        return val
    if ptype == "title":
        return {"title": markdown.md_to_rich_text("" if val is None else str(val))}
    if ptype == "rich_text":
        return {"rich_text": markdown.md_to_rich_text("" if val is None else str(val))}
    if ptype == "status":
        return {"status": {"name": str(val)} if val not in (None, "") else None}
    if ptype == "select":
        return {"select": {"name": str(val)} if val not in (None, "") else None}
    if ptype == "multi_select":
        if val in (None, "", []):
            items: list[str] = []
        elif isinstance(val, list):
            items = [str(x).strip() for x in val if str(x).strip()]
        else:
            items = [x.strip() for x in str(val).split(",") if x.strip()]
        return {"multi_select": [{"name": x} for x in items]}
    if ptype == "checkbox":
        if isinstance(val, bool):
            b = val
        else:
            b = str(val).strip().lower() in ("true", "1", "yes", "checked")
        return {"checkbox": b}
    if ptype == "number":
        if val in (None, ""):
            return {"number": None}
        num = float(val)
        return {"number": int(num) if num.is_integer() else num}
    if ptype == "date":
        if val in (None, ""):
            return {"date": None}
        if isinstance(val, dict):
            return {"date": val}
        s = str(val).strip()
        if ".." in s:
            start, end = s.split("..", 1)
            return {"date": {"start": start.strip(), "end": end.strip() or None}}
        return {"date": {"start": s}}
    if ptype in ("url", "email", "phone_number"):
        return {ptype: str(val).strip() if val not in (None, "") else None}
    if ptype == "relation":
        if val in (None, "", []):
            raw_ids: list[str] = []
        elif isinstance(val, list):
            raw_ids = [str(x).strip() for x in val if str(x).strip()]
        else:
            raw_ids = [x.strip() for x in str(val).split(",") if x.strip()]
        return {"relation": [{"id": api.normalize_id(x)} for x in raw_ids]}
    if ptype == "people":
        if val in (None, "", []):
            specs: list[str] = []
        elif isinstance(val, list):
            specs = [str(x).strip() for x in val if str(x).strip()]
        else:
            specs = [x.strip() for x in str(val).split(",") if x.strip()]
        return {"people": [{"object": "user", "id": resolve_user_id(x)} for x in specs]}

    print(f"Error: property '{prop_name}' has read-only or unsupported type '{ptype}'.", file=sys.stderr)
    sys.exit(1)


def split_or_truncate_comment(text: str, *, truncate: bool = False, cap: int = api.COMMENT_CAP) -> tuple[list[str], bool]:
    norm = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not norm:
        print("Error: comment text is empty.", file=sys.stderr)
        sys.exit(2)
    if len(norm) < cap:
        return [norm], False
    if truncate:
        total = len(norm)
        kept = cap - 1
        while kept + 1 + len(f"[cut: {kept} of {total} characters]") > cap - 1:
            kept -= 1
        return [f"{norm[:kept]}\n[cut: {kept} of {total} characters]"], True

    # Multi-part split near newline/space boundaries
    body_budget = cap - 40
    raw_parts: list[str] = []
    rem = norm
    while len(rem) > body_budget:
        cut = rem.rfind("\n", 0, body_budget)
        if cut < body_budget // 2:
            cut = rem.rfind(" ", 0, body_budget)
        if cut < body_budget // 2:
            cut = body_budget
        raw_parts.append(rem[:cut].rstrip())
        rem = rem[cut:].lstrip()
    if rem:
        raw_parts.append(rem)
    total_parts = len(raw_parts)
    if total_parts == 1:
        return raw_parts, False
    return [f"[part {idx}/{total_parts}]\n{chunk}" for idx, chunk in enumerate(raw_parts, 1)], False


def fetch_comments(page_id: str) -> list[dict]:
    pid = api.normalize_id(page_id)
    items: list[dict] = []
    cursor = None
    while True:
        qs = f"?block_id={pid}&page_size=100" + (f"&start_cursor={cursor}" if cursor else "")
        res = api.api_request("GET", f"/comments{qs}")
        items.extend(res.get("results", []))
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    return items


def post_verified_comments(
    page_id: str,
    text: str,
    *,
    mention_spec: str | None = None,
    truncate: bool = False,
) -> dict:
    pid = api.normalize_id(page_id)
    mention_uid = resolve_user_id(mention_spec) if mention_spec else None
    chunks, was_truncated = split_or_truncate_comment(text, truncate=truncate)
    posted_ids: list[str] = []

    for idx, chunk in enumerate(chunks):
        rt: list[dict] = []
        if mention_uid and idx == 0:
            rt.append({"type": "mention", "mention": {"type": "user", "user": {"id": mention_uid}}})
            rt.append({"type": "text", "text": {"content": " "}})
        rt.extend(markdown.md_to_rich_text(chunk))
        res = api.api_request("POST", "/comments", {"parent": {"page_id": pid}, "rich_text": rt})
        posted_ids.append(res.get("id", ""))

    # Mandatory read-back verification
    all_comments = fetch_comments(pid)
    by_id = {c.get("id"): c for c in all_comments}
    missing_ids = [cid for cid in posted_ids if cid not in by_id]
    if missing_ids:
        print(f"Error: comment read-back failed for {pid}; missing comment IDs {missing_ids}.", file=sys.stderr)
        sys.exit(1)
    if mention_uid:
        first_rt = by_id[posted_ids[0]].get("rich_text", [])
        has_mention = any(
            span.get("type") == "mention"
            and api.hex32(((span.get("mention") or {}).get("user") or {}).get("id", "")) == api.hex32(mention_uid)
            for span in first_rt
        )
        if not has_mention:
            print(f"Error: comment read-back failed user mention verification for {mention_uid}.", file=sys.stderr)
            sys.exit(1)

    return {
        "comment_ids": posted_ids,
        "parts": len(chunks),
        "truncated": was_truncated,
        "total_comments_on_page": len(all_comments),
        "mention_user_id": mention_uid,
    }


def _read_text_arg(args, *, text_attr: str = "text", file_attr: str = "file", stdin_attr: str = "stdin") -> str:
    if getattr(args, stdin_attr, False):
        return sys.stdin.read()
    fpath = getattr(args, file_attr, None)
    if fpath:
        return Path(fpath).expanduser().read_text(encoding="utf-8")
    tval = getattr(args, text_attr, None)
    if tval is not None:
        return tval
    return ""
