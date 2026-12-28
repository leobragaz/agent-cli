"""Markdown-to-Notion conversion, rich-text helpers, block tree helpers, and rendering."""

from __future__ import annotations

import json
import re

from notion_cli import api

INLINE_RE = re.compile(
    r"(\[([^\]]+)\]\(([^)]+)\)|`([^`]+)`|\*\*([^*]+)\*\*)"
)

HEADING_LEVELS = {"heading_1": 1, "heading_2": 2, "heading_3": 3}


def _chunk_str(text: str, size: int = api.MAX_TEXT_SPAN) -> list[str]:
    if not text:
        return [""]
    return [text[i : i + size] for i in range(0, len(text), size)]


def _text_spans(content: str, *, annotations: dict | None = None, link: str | None = None) -> list[dict]:
    items = []
    for piece in _chunk_str(content, api.MAX_TEXT_SPAN):
        t_obj: dict = {"content": piece}
        if link:
            t_obj["link"] = {"url": link}
        span: dict = {"type": "text", "text": t_obj}
        if annotations:
            span["annotations"] = dict(annotations)
        items.append(span)
    return items


def rich_text_to_str(rt_list: list) -> str:
    parts = []
    for item in rt_list or []:
        plain = item.get("plain_text", "")
        itype = item.get("type")
        href = item.get("href")
        if itype == "mention":
            mention = item.get("mention", {})
            mtype = mention.get("type")
            if mtype == "page":
                pid = mention.get("page", {}).get("id", "")
                parts.append(f"[{plain or 'page'}](notion://{pid})")
                continue
            if mtype == "database":
                did = mention.get("database", {}).get("id", "")
                parts.append(f"[{plain or 'db'}](notion://db/{did})")
                continue
            if mtype == "user":
                u = mention.get("user", {})
                uid = u.get("id", "")
                uname = plain.lstrip("@") or u.get("name") or "user"
                parts.append(f"[@{uname}](notion://user/{uid})")
                continue
        if href:
            if "notion.so/" in href or "notion.com/" in href:
                m = api.HEX32_RE.search(href)
                if m and "#" not in href:
                    parts.append(f"[{plain}](notion://{m.group(1)})")
                    continue
            parts.append(f"[{plain}]({href})")
            continue
        parts.append(plain)
    return "".join(parts)


def md_to_rich_text(text: str) -> list[dict]:
    """Convert inline markdown (links, notion:// page/db/user mentions, **bold**, `code`) to Notion rich_text."""
    result: list[dict] = []
    pos = 0
    for m in INLINE_RE.finditer(text):
        if m.start() > pos:
            result.extend(_text_spans(text[pos : m.start()]))
        if m.group(2) is not None:  # [label](target)
            label, target = m.group(2), m.group(3).strip()
            if target.startswith("notion://db/"):
                did = api.normalize_id(target[len("notion://db/") :])
                result.append({"type": "mention", "mention": {"type": "database", "database": {"id": did}}})
            elif target.startswith("notion://user/"):
                uid = api.normalize_id(target[len("notion://user/") :])
                result.append({"type": "mention", "mention": {"type": "user", "user": {"id": uid}}})
            elif target.startswith("notion://"):
                pid = api.normalize_id(target[len("notion://") :])
                result.append({"type": "mention", "mention": {"type": "page", "page": {"id": pid}}})
            else:
                result.extend(_text_spans(label, link=target))
        elif m.group(4) is not None:  # `code`
            result.extend(_text_spans(m.group(4), annotations={"code": True}))
        elif m.group(5) is not None:  # **bold**
            result.extend(_text_spans(m.group(5), annotations={"bold": True}))
        pos = m.end()
    if pos < len(text):
        result.extend(_text_spans(text[pos:]))
    return result or [{"type": "text", "text": {"content": ""}}]


def md_to_blocks(text: str) -> list[dict]:
    """Convert Markdown into Notion API block objects."""
    blocks: list[dict] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue

        if stripped.startswith("```"):
            raw_lang = stripped[3:].strip()
            lang_aliases = {
                "": "plain text",
                "text": "plain text",
                "txt": "plain text",
                "plaintext": "plain text",
            }
            lang = lang_aliases.get(raw_lang.lower(), raw_lang)
            code_lines = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1  # skip closing fence
            blocks.append(
                {
                    "object": "block",
                    "type": "code",
                    "code": {
                        "language": lang,
                        "rich_text": _text_spans("\n".join(code_lines)),
                    },
                }
            )
            continue

        # Markdown pipe table -> native Notion table block
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            raw_rows: list[list[str]] = []
            has_header = False
            while i < len(lines):
                tline = lines[i].strip()
                if not (tline.startswith("|") and tline.endswith("|") and tline.count("|") >= 2):
                    break
                cells = [c.strip() for c in tline[1:-1].split("|")]
                if all(re.fullmatch(r":?-{2,}:?", c or "---") for c in cells):
                    has_header = True
                else:
                    raw_rows.append(cells)
                i += 1
            if raw_rows:
                width = max(len(r) for r in raw_rows)
                # Notion limits a single table append payload to <= 100 children rows
                table_children = []
                for r in raw_rows[:99]:
                    padded = r + [""] * (width - len(r))
                    table_children.append(
                        {
                            "object": "block",
                            "type": "table_row",
                            "table_row": {"cells": [md_to_rich_text(c) for c in padded]},
                        }
                    )
                blocks.append(
                    {
                        "object": "block",
                        "type": "table",
                        "table": {
                            "table_width": width,
                            "has_column_header": has_header,
                            "has_row_header": False,
                            "children": table_children,
                        },
                    }
                )
            continue

        if stripped == "---":
            blocks.append({"object": "block", "type": "divider", "divider": {}})
        elif stripped.startswith("### "):
            blocks.append({"object": "block", "type": "heading_3", "heading_3": {"rich_text": md_to_rich_text(stripped[4:])}})
        elif stripped.startswith("## "):
            blocks.append({"object": "block", "type": "heading_2", "heading_2": {"rich_text": md_to_rich_text(stripped[3:])}})
        elif stripped.startswith("# "):
            blocks.append({"object": "block", "type": "heading_1", "heading_1": {"rich_text": md_to_rich_text(stripped[2:])}})
        elif stripped.startswith("- [x] ") or stripped.startswith("- [X] "):
            blocks.append({"object": "block", "type": "to_do", "to_do": {"rich_text": md_to_rich_text(stripped[6:]), "checked": True}})
        elif stripped.startswith("- [ ] "):
            blocks.append({"object": "block", "type": "to_do", "to_do": {"rich_text": md_to_rich_text(stripped[6:]), "checked": False}})
        elif stripped.startswith("- ") or stripped.startswith("* "):
            blocks.append({"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": md_to_rich_text(stripped[2:])}})
        elif re.match(r"^\d+\.\s+", stripped):
            content = re.sub(r"^\d+\.\s+", "", stripped)
            blocks.append({"object": "block", "type": "numbered_list_item", "numbered_list_item": {"rich_text": md_to_rich_text(content)}})
        elif stripped.startswith("> [!CALLOUT]"):
            rest = stripped[len("> [!CALLOUT]") :].strip()
            emoji = "💡"
            if rest and ord(rest[0]) > 127:
                parts = rest.split(" ", 1)
                emoji = parts[0]
                rest = parts[1].strip() if len(parts) > 1 else ""
            blocks.append(
                {
                    "object": "block",
                    "type": "callout",
                    "callout": {
                        "icon": {"type": "emoji", "emoji": emoji},
                        "rich_text": md_to_rich_text(rest),
                    },
                }
            )
        elif stripped.startswith("> "):
            blocks.append({"object": "block", "type": "quote", "quote": {"rich_text": md_to_rich_text(stripped[2:])}})
        else:
            blocks.append({"object": "block", "type": "paragraph", "paragraph": {"rich_text": md_to_rich_text(stripped)}})
        i += 1
    return blocks


def _extract_media_url(data: dict) -> str:
    if "url" in data and isinstance(data["url"], str):
        return data["url"]
    mtype = data.get("type")
    if mtype and isinstance(data.get(mtype), dict):
        return data[mtype].get("url", "")
    return ""


def render_blocks(
    blocks: list[dict],
    indent: int = 0,
    show_ids: bool = False,
    max_depth: int = 2,
    *,
    raise_on_error: bool = False,
) -> list[str]:
    out: list[str] = []
    pad = "  " * indent
    for blk in blocks:
        bid = blk.get("id", "")
        btype = blk.get("type", "")
        data = blk.get(btype, {})
        prefix = f"[{bid}] " if show_ids else ""
        text = rich_text_to_str(data.get("rich_text", [])) if isinstance(data, dict) else ""

        def _get_kids() -> list[dict]:
            if "children" in blk and isinstance(blk["children"], list):
                return blk["children"]
            if isinstance(data, dict) and isinstance(data.get("children"), list):
                return data["children"]
            return api.fetch_children(bid, raise_on_error=raise_on_error)

        line = ""
        if btype == "paragraph":
            line = f"{pad}{prefix}{text}" if text else (f"{pad}{prefix}(empty)" if show_ids else "")
        elif btype == "heading_1":
            line = f"{pad}{prefix}# {text}"
        elif btype == "heading_2":
            line = f"{pad}{prefix}## {text}"
        elif btype == "heading_3":
            line = f"{pad}{prefix}### {text}"
        elif btype == "bulleted_list_item":
            line = f"{pad}{prefix}- {text}"
        elif btype == "numbered_list_item":
            line = f"{pad}{prefix}1. {text}"
        elif btype == "to_do":
            mark = "x" if data.get("checked") else " "
            line = f"{pad}{prefix}- [{mark}] {text}"
        elif btype == "callout":
            icon = (data.get("icon") or {}).get("emoji", "")
            ipref = f"{icon} " if icon else ""
            line = f"{pad}{prefix}> {ipref}{text}"
        elif btype in ("toggle", "quote"):
            tag = "[toggle] " if btype == "toggle" else ""
            line = f"{pad}{prefix}> {tag}{text}"
        elif btype == "code":
            lang = data.get("language", "")
            line = f"{pad}{prefix}```{lang}\n{text}\n{pad}```"
        elif btype == "divider":
            line = f"{pad}{prefix}---"
        elif btype == "bookmark":
            line = f"{pad}{prefix}[Bookmark]({data.get('url', '')})"
        elif btype in ("embed", "file", "pdf", "image", "video"):
            url = _extract_media_url(data)
            cap = rich_text_to_str(data.get("caption", [])) or btype.capitalize()
            line = f"{pad}{prefix}[{cap}]({url})"
        elif btype == "link_to_page":
            ltype = data.get("type", "")
            target = data.get(ltype, "")
            line = f"{pad}{prefix}[Link to {ltype}](notion://{target})"
        elif btype == "child_page":
            line = f"{pad}{prefix}[Child Page: {data.get('title', '')}](notion://{bid})"
        elif btype == "child_database":
            line = f"{pad}{prefix}[Child DB: {data.get('title', '')}](notion://db/{bid})"
        elif btype == "table":
            if show_ids:
                out.append(f"{pad}[{bid}] (table)")
            rows = _get_kids()
            for idx, r in enumerate(rows):
                if r.get("type") == "table_row":
                    rpref = f"[{r.get('id')}] " if show_ids else ""
                    cells = [rich_text_to_str(c).replace("\n", " ") for c in r["table_row"].get("cells", [])]
                    out.append(f"{pad}{rpref}| " + " | ".join(cells) + " |")
                    if idx == 0 and not show_ids:
                        out.append(f"{pad}| " + " | ".join("---" for _ in cells) + " |")
            continue
        elif btype in ("column_list", "column", "synced_block"):
            if show_ids:
                out.append(f"{pad}[{bid}] ({btype})")
            if (blk.get("has_children") or blk.get("children")) and indent < max_depth:
                out.extend(render_blocks(_get_kids(), indent=indent, show_ids=show_ids, max_depth=max_depth, raise_on_error=raise_on_error))
            continue
        else:
            line = f"{pad}{prefix}[{btype}] {text}".rstrip()

        if line:
            out.append(line)

        if (blk.get("has_children") or blk.get("children")) and btype not in ("child_page", "child_database", "table") and indent < max_depth:
            out.extend(render_blocks(_get_kids(), indent=indent + 1, show_ids=show_ids, max_depth=max_depth, raise_on_error=raise_on_error))
    return out


def _block_plain_text(blk: dict) -> str:
    btype = blk.get("type", "")
    data = blk.get(btype)
    if not isinstance(data, dict):
        return ""
    return "".join(s.get("plain_text", "") for s in data.get("rich_text", []))


def _norm_heading(text: str) -> str:
    return re.sub(r"^#+\s*", "", (text or "").strip()).strip().casefold()


def slice_section_blocks(blocks: list[dict], section_heading: str) -> tuple[list[dict], bool]:
    """Return blocks belonging to the first heading matching section_heading."""
    want = _norm_heading(section_heading)
    start_idx = None
    start_level = None
    for i, blk in enumerate(blocks):
        btype = blk.get("type", "")
        if btype in HEADING_LEVELS and _norm_heading(_block_plain_text(blk)) == want:
            start_idx = i
            start_level = HEADING_LEVELS[btype]
            break
    if start_idx is None:
        return [], False
    end_idx = len(blocks)
    for j in range(start_idx + 1, len(blocks)):
        btype = blocks[j].get("type", "")
        if btype in HEADING_LEVELS and HEADING_LEVELS[btype] <= start_level:
            end_idx = j
            break
    return blocks[start_idx:end_idx], True


def _prune_nulls(val):
    if isinstance(val, dict):
        return {k: _prune_nulls(v) for k, v in val.items() if v is not None}
    if isinstance(val, list):
        return [_prune_nulls(v) for v in val]
    return val


def _block_children_list(blk: dict) -> list[dict]:
    kids = blk.get("children")
    if kids is None:
        btype = blk.get("type", "")
        data = blk.get(btype)
        if isinstance(data, dict):
            kids = data.get("children")
    return kids or []


def _norm_annotations(ann: dict | None) -> dict:
    if not isinstance(ann, dict):
        return {}
    out = {}
    for k, v in ann.items():
        if k == "color":
            if v and v != "default":
                out[k] = v
        elif v:
            out[k] = bool(v)
    return out


def _clean_rt_span_for_write(span: dict) -> dict:
    """Convert a GET rich_text span into a clean write-safe span."""
    stype = span.get("type", "text")
    ann = _norm_annotations(span.get("annotations"))
    if stype == "text":
        t_in = span.get("text") or {}
        content = str(t_in.get("content", span.get("plain_text", "")))
        t_out: dict = {"content": content}
        link_url = ((t_in.get("link") or {}).get("url")) or span.get("href")
        if link_url:
            t_out["link"] = {"url": str(link_url)}
        res: dict = {"type": "text", "text": t_out}
        if ann:
            res["annotations"] = ann
        return res
    if stype == "mention":
        m_in = dict(span.get("mention") or {})
        mtype = m_in.get("type")
        if mtype == "page" and isinstance(m_in.get("page"), dict):
            m_out = {"type": "page", "page": {"id": api.hex32(m_in["page"].get("id", ""))}}
        elif mtype == "database" and isinstance(m_in.get("database"), dict):
            m_out = {"type": "database", "database": {"id": api.hex32(m_in["database"].get("id", ""))}}
        elif mtype == "user" and isinstance(m_in.get("user"), dict):
            m_out = {"type": "user", "user": {"id": api.hex32(m_in["user"].get("id", ""))}}
        elif mtype in ("link_preview", "link_mention"):
            url = ((m_in.get(mtype) or {}).get("url") or span.get("href") or "").strip()
            txt = str(span.get("plain_text") or url or "link")
            t_out: dict = {"content": txt}
            if url:
                t_out["link"] = {"url": url}
            res = {"type": "text", "text": t_out}
            if ann:
                res["annotations"] = ann
            return res
        else:
            m_out = _prune_nulls(m_in)
        res = {"type": "mention", "mention": m_out}
        if ann:
            res["annotations"] = ann
        return res
    if stype == "equation":
        eq = dict(span.get("equation") or {})
        res = {"type": "equation", "equation": {"expression": str(eq.get("expression", ""))}}
        if ann:
            res["annotations"] = ann
        return res
    return _prune_nulls({k: v for k, v in span.items() if k not in ("plain_text", "href")})


def _rt_run_key(span: dict) -> str:
    if span.get("type") != "text":
        return ""
    sig = {
        "annotations": span.get("annotations") or {},
        "link": ((span.get("text") or {}).get("link") or {}).get("url") or "",
    }
    return json.dumps(sig, sort_keys=True, ensure_ascii=False)


def _coalesce_write_rich_text(spans: list, *, chunk_for_write: bool = False) -> list[dict]:
    cleaned = [_clean_rt_span_for_write(s) for s in (spans or []) if isinstance(s, dict)]
    merged: list[dict] = []
    for sp in cleaned:
        if sp.get("type") == "text" and merged and merged[-1].get("type") == "text":
            if _rt_run_key(merged[-1]) == _rt_run_key(sp):
                merged[-1]["text"]["content"] += sp["text"]["content"]
                continue
        merged.append(sp)
    if not chunk_for_write:
        return merged
    # Enforce Notion's 2,000-char rich_text span cap on outbound writes
    chunked: list[dict] = []
    for sp in merged:
        if sp.get("type") == "text":
            content = (sp.get("text") or {}).get("content", "")
            if len(content) > api.MAX_TEXT_SPAN:
                for piece in _chunk_str(content, api.MAX_TEXT_SPAN):
                    piece_sp = json.loads(json.dumps(sp))
                    piece_sp["text"]["content"] = piece
                    chunked.append(piece_sp)
                continue
        chunked.append(sp)
    return chunked


def _fetch_blocks_tree(block_id: str, *, raise_on_error: bool = True) -> list[dict]:
    """Fetch all blocks recursively, attaching children to each block's 'children' key."""
    items = api.fetch_children(block_id, raise_on_error=raise_on_error)
    for blk in items:
        btype = blk.get("type", "")
        if blk.get("has_children") and btype not in ("child_page", "child_database"):
            blk["children"] = _fetch_blocks_tree(api.hex32(blk["id"]), raise_on_error=raise_on_error)
    return items
