# agent-cli

Personal collection of zero-MCP, dependency-light CLI tools built for AI coding agents (`agy`, `claude`, `hermes`) and software-factory supervisors (`Comb`).

## Design Principles

1. **Zero MCP Overhead (`$0` Schema Tax):** Every external service integration runs as a fast, deterministic CLI (`<2 s`) rather than a stateful MCP server injecting thousands of tool-schema tokens into every LLM turn.
2. **Stdlib-First / Self-Contained Executables:** Executables in `bin/` run directly on stock macOS / Linux Python 3 (`#!/usr/bin/env python3`) without fragile virtualenv activation or background daemons.
3. **Keychain-First, Zero Secret Leaks:** Credentials resolve in-process (explicit env var → path pointer env var → macOS Keychain → scoped local `.env` fallback). Commands such as `auth-check` verify connectivity and report the credential source label without ever printing secret values or requiring shell `source .env`.
4. **Verified Writes:** State-mutating subcommands read back the remote resource before exiting `0`, auto-chunking payloads that exceed upstream API limits.

## Tool Catalog

| CLI | Path | Purpose | Docs |
| :--- | :--- | :--- | :--- |
| `notion-cli` | `bin/notion-cli` | Unified Notion API client for wikis, tasks, sprints, surgical block edits, and read-back-verified status/comment transitions | [docs/notion-cli.md](docs/notion-cli.md) |

## Quick Install

```bash
git clone https://github.com/leobragaz/agent-cli.git ~/Repositories/agent-cli
cd ~/Repositories/agent-cli
./install.sh            # atomic 0755 copy of bin/* -> ~/.local/bin/
# or: ./install.sh --link   # symlink ~/.local/bin/<tool> -> ~/Repositories/agent-cli/bin/<tool>
# optional: also install the portable wiki agent skill into your agent's skills directory
./install.sh --skills-dir ~/.agents/skills
```

Ensure `~/.local/bin` is on your `PATH`, then configure your Notion integration token and verify connectivity:

```bash
# macOS Keychain:
security add-generic-password -U -a "$USER" -s "NOTION_TOKEN" -w
# Or cross-platform env file (Linux / macOS without Keychain):
mkdir -p ~/.config/notion-cli && chmod 700 ~/.config/notion-cli
printf 'NOTION_TOKEN=replace_with_token\n' > ~/.config/notion-cli/env
chmod 600 ~/.config/notion-cli/env

notion-cli auth-check
```

## Portable Wiki Quick Start

`notion-cli wiki` manages a federated set of Notion wikis backed by one registry page (`Wiki Home ▸ Index`) and local configuration in `~/.config/notion-cli/wiki.json`.

```bash
# 1a. Connect to an existing Wiki Home ▸ Index registry page:
notion-cli wiki use <registry-page-id-or-url>

# 1b. Or bootstrap a brand-new Wiki Home under any shared parent page:
notion-cli wiki init-home <parent-page-id-or-url>

# 2. Create a new wiki (creates Landing, Index, Log, Schema, then registers it):
notion-cli wiki init "Atlas" --type "Product" --scope "Core platform docs"

# 3. List, orient, and verify wikis:
notion-cli wiki list
notion-cli wiki orient "Atlas"
notion-cli wiki check

# 4. Append a dated Log entry (file line 1: `## YYYY-MM-DD — Short title`):
printf '## 2026-12-28 — Initial setup\n- Verified CLI workflow.\n' > entry.md
notion-cli wiki log "Atlas" --file entry.md

# 5. Audit budgets and run deterministic maintenance:
notion-cli wiki health --all
notion-cli wiki tidy --all --dry-run
notion-cli wiki tidy --all
# If any wiki fails tidy, inspect the 4-part error message and resume with:
notion-cli wiki tidy --failed
```

Optional config keys in `~/.config/notion-cli/wiki.json`:
- `registry`: registry Index page ID (overridden by `NOTION_WIKI_REGISTRY`)
- `extra`: private wikis kept outside the shared registry (`[{"name", "index", "log", "schema"}]`)
- `approvers`: list of Notion user IDs (`notion-cli users`) permitted to approve level 3 proposals on the `Maintenance` page

See [docs/notion-cli.md](docs/notion-cli.md) for the full command reference and `skills/wiki/SKILL.md` for the portable agent skill.

## Testing & Adding New Tools

Every new tool added to this repository follows three conventions:

1. Executable in `bin/<service>-cli` (`chmod 755`, `--help` and `--json` support, `auth-check` subcommand that never prints secrets).
2. Usage reference in `docs/<service>-cli.md`.
3. Offline `$0` unit tests in `tests/test_<service>_cli.py`.

Run all checks locally:

```bash
./install.sh --check
python3 -m unittest discover -s tests -v
```
