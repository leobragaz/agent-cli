"""Notion API HTTP client, ID normalization, token resolution, and block pagination."""

from __future__ import annotations

from pathlib import Path
import getpass
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

API_BASE = "https://api.notion.com/v1"

NOTION_VERSION = "2022-06-28"

NOTION_POS_VERSION = "2026-03-11"

MAX_TEXT_SPAN = 1900

COMMENT_CAP = 1800

HEX32_RE = re.compile(
    r"([0-9a-fA-F]{32}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)

TOKEN_ENV_KEYS = ("NOTION_TOKEN", "NOTION_API_TOKEN", "NOTION_READONLY_TOKEN")

FALLBACK_ENV_FILES = (
    "~/.config/notion-cli/env",
    "~/.hermes/profiles/builder/.env",
    "~/.hermes/.env",
)


class NotionAPIError(Exception):
    """Structured error raised when api_request(..., raise_on_error=True) fails."""

    def __init__(
        self,
        status: int | None,
        method: str,
        path: str,
        message: str,
        *,
        is_network: bool = False,
    ) -> None:
        self.status = status
        self.method = method
        self.path = path
        self.message = message
        self.is_network = is_network
        label = f"Network error on {method} {path}: {message}" if is_network else f"Notion API error ({status}) on {method} {path}: {message}"
        super().__init__(label)


def normalize_id(raw: str) -> str:
    """Extract a Notion ID from a raw 32-hex ID, hyphenated UUID, or Notion URL."""
    s = str(raw or "").strip()
    if "/" in s:
        base = s.split("?", 1)[0].split("#", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        m_tail = re.search(r"([0-9a-fA-F]{32})$", base.replace("-", ""))
        if m_tail:
            return m_tail.group(1).lower()
    matches = HEX32_RE.findall(s)
    if matches:
        return matches[-1].replace("-", "").lower()
    return s


def hex32(raw: str) -> str:
    """Normalize an ID strictly to 32 lowercase hex characters."""
    nid = normalize_id(raw).replace("-", "").lower()
    return nid


def _read_token_from_env_file(path_str: str) -> str | None:
    p = Path(path_str).expanduser()
    if not p.is_file():
        return None
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    found: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1].strip()
        if k in TOKEN_ENV_KEYS and v:
            found[k] = v
    for k in TOKEN_ENV_KEYS:
        if k in found:
            return found[k]
    return None


def resolve_token_with_source() -> tuple[str, str]:
    """Return (token, source_label) without ever printing the token."""
    for key in TOKEN_ENV_KEYS:
        val = (os.environ.get(key) or "").strip()
        if val:
            return val, f"env:{key}"

    dispatch_env = (os.environ.get("SA_DISPATCH_NOTION_ENV") or "").strip()
    if dispatch_env:
        tok = _read_token_from_env_file(dispatch_env)
        if tok:
            return tok, "env-file:SA_DISPATCH_NOTION_ENV"

    user = getpass.getuser()
    for service in ("NOTION_TOKEN", "NOTION_API_TOKEN"):
        try:
            res = subprocess.run(
                ["security", "find-generic-password", "-a", user, "-s", service, "-w"],
                capture_output=True,
                text=True,
                check=True,
            )
            tok = res.stdout.strip()
            if tok:
                return tok, f"keychain:{service}"
        except (subprocess.CalledProcessError, FileNotFoundError):
            pass

    for candidate in FALLBACK_ENV_FILES:
        tok = _read_token_from_env_file(candidate)
        if tok:
            return tok, f"env-file:{candidate}"

    print(
        "Error: Notion token not found in environment, SA_DISPATCH_NOTION_ENV, macOS Keychain, ~/.config/notion-cli/env, or Hermes .env.\n"
        "Store it in Keychain with: security add-generic-password -U -a \"$USER\" -s \"NOTION_TOKEN\" -w\n"
        "Or write NOTION_TOKEN=... to ~/.config/notion-cli/env (chmod 600).",
        file=sys.stderr,
    )
    sys.exit(1)


def get_token() -> str:
    token, _ = resolve_token_with_source()
    return token


def api_request(
    method: str,
    path: str,
    body: dict | None = None,
    *,
    version: str = NOTION_VERSION,
    retries: int = 3,
    raise_on_error: bool = False,
) -> dict:
    token = get_token()
    url = f"{API_BASE}{path}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": version,
        "Content-Type": "application/json",
    }
    attempt = 0
    while True:
        attempt += 1
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=35) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            if e.code in (429, 502, 503, 504) and attempt <= retries:
                retry_after = e.headers.get("Retry-After") if e.headers else None
                wait_s = float(retry_after) if (retry_after and retry_after.isdigit()) else (1.5 * attempt)
                time.sleep(min(wait_s, 15.0))
                continue
            try:
                msg = json.loads(err_body).get("message", err_body)
            except json.JSONDecodeError:
                msg = err_body
            if raise_on_error:
                raise NotionAPIError(e.code, method, path, str(msg))
            print(f"Notion API error ({e.code}) on {method} {path}: {msg}", file=sys.stderr)
            sys.exit(1)
        except urllib.error.URLError as e:
            if attempt <= retries:
                time.sleep(1.5 * attempt)
                continue
            if raise_on_error:
                raise NotionAPIError(None, method, path, str(e.reason), is_network=True)
            print(f"Network error on {method} {path}: {e.reason}", file=sys.stderr)
            sys.exit(1)


def fetch_children_page(
    block_id: str,
    *,
    page_size: int = 100,
    start_cursor: str | None = None,
    raise_on_error: bool = False,
) -> tuple[list[dict], bool, str | None]:
    qs = f"?page_size={min(max(page_size, 1), 100)}" + (f"&start_cursor={start_cursor}" if start_cursor else "")
    res = api_request("GET", f"/blocks/{block_id}/children{qs}", raise_on_error=raise_on_error)
    return res.get("results", []), bool(res.get("has_more")), res.get("next_cursor")


def fetch_children(block_id: str, *, raise_on_error: bool = False) -> list[dict]:
    items: list[dict] = []
    cursor = None
    while True:
        batch, has_more, cursor = fetch_children_page(
            block_id, page_size=100, start_cursor=cursor, raise_on_error=raise_on_error
        )
        items.extend(batch)
        if not has_more:
            break
    return items
