# agent-cli

> Install tools from github.com/leobragaz/agent-cli. Follow AGENTS.md.

Give that sentence to your coding agent to run the guided install.

Zero-MCP, dependency-light CLI tools built for AI coding agents (`claude`, `agy`, `hermes`, `codex`) and automated agent workflows.

## Design Principles

1. **Zero MCP Overhead (`$0` Schema Tax):** Every external service integration runs as a fast, deterministic CLI (`<2 s`) rather than a stateful MCP server injecting thousands of tool-schema tokens into every LLM turn.
2. **Stdlib-First / Self-Contained Packages:** Tools run directly on stock macOS / Linux Python 3.9+ (`#!/usr/bin/env python3`) with zero external dependencies and no virtualenv activation.
3. **Keychain-First, Zero Secret Leaks:** Credentials resolve in-process (explicit env var → path pointer env var → macOS Keychain → scoped local `.env` fallback). Commands such as `auth-check` verify connectivity and report the credential source label without ever printing secret values or requiring shell `source .env`.
4. **Verified Writes:** State-mutating subcommands read back the remote resource before exiting `0`, auto-chunking payloads that exceed upstream API limits.

## Tool Catalog

| CLI | Launcher / Package | Purpose | Docs |
| :--- | :--- | :--- | :--- |
| `notion-cli` | `bin/notion-cli` (`src/notion_cli/`) | Unified Notion API client for wikis, tasks, sprints, surgical block edits, and read-back-verified status/comment transitions | [docs/setup.md](docs/setup.md), [docs/notion-cli.md](docs/notion-cli.md) |

## Quick Install

### With an AI agent

Tell your agent:

```text
Install tools from github.com/leobragaz/agent-cli. Follow AGENTS.md.
```

### From a terminal

```bash
git clone https://github.com/leobragaz/agent-cli.git ~/Repositories/agent-cli
cd ~/Repositories/agent-cli
./install.sh                                          # interactive menu in a terminal
./install.sh --plan --json                            # inspect tools, detected agents, and choices
./install.sh --tools notion-cli --agents claude,agy   # non-interactive install + agent wiring
./install.sh --status                                 # check installed versions and wired agents
./install.sh --update                                 # update already-installed tools
./install.sh --rollback notion-cli                    # roll back to the previous version
./install.sh --remove notion-cli                      # remove CLI, managed skills, and marked blocks
```

Legacy flags remain supported:

```bash
./install.sh --check                          # validate manifests, syntax, and --help
./install.sh --dest ~/.local/bin --copy       # atomic versioned install (default)
./install.sh --dest ~/.local/bin --link       # symlink ~/.local/bin/<tool> -> repo
./install.sh --skills-dir ~/.agents/skills    # copy bundled skills into a target folder
```

Versioned installs store compiled bytecode under `~/.local/share/agent-cli/<tool>/<version>/`, replace `~/.local/bin/<tool>` atomically, keep the previous version for rollback, and track file hashes in `~/.local/share/agent-cli/installed.json`. Externally managed or locally modified skills are never overwritten.

Agent paths live in one data file ([installer/agents.json](installer/agents.json)):
- `claude`: `~/.claude/skills`, `~/.claude/CLAUDE.md`
- `agy`: `~/.gemini/config/skills`, `~/.gemini/config/rules/agent-cli.md`
- `hermes` and `hermes:<profile>`: `~/.hermes/skills` / `~/.hermes/SOUL.md` (and per profile under `~/.hermes/profiles/<name>/`)
- `codex`: `~/.agents/skills`, `~/.codex/AGENTS.md`
- `custom:<dir>`: `<dir>/skills`, `<dir>/AGENTS.md`

Ensure `~/.local/bin` is on your `PATH`, then follow [docs/setup.md](docs/setup.md) to create a Notion connection, connect your top page, store your token in your own terminal, and verify connectivity:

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

# 5. Audit budgets and preview or run deterministic maintenance:
notion-cli wiki health --all
notion-cli wiki tidy --all --dry-run
notion-cli wiki tidy --all
# If any wiki fails tidy, inspect the 4-part error message and resume with:
notion-cli wiki tidy --failed
```

> **Note:** `notion-cli wiki tidy` **modifies live Notion pages**. It performs up to 6 deterministic repairs:
> 1. Archives oldest Log entries when the Log exceeds 30,000 characters down to 20,000 characters or less (always keeping at least the newest 5 entries).
> 2. Moves misplaced dated Log entries into chronological order.
> 3. Adds missing Index lines for content pages using their first sentence.
> 4. Moves excess session lines (beyond 10) from the Index `Sessions` section to `Session archive`.
> 5. Consolidates multiple archive links onto one `Archive` page with a single Index link.
> 6. Writes `last_tidy` in the wiki's `Local conventions` block (adding the block if absent).
>
> Preview planned changes without editing Notion by running `notion-cli wiki tidy --all --dry-run` (or `notion-cli wiki tidy "<Name>" --dry-run`). To turn off automatic maintenance for a wiki, set `maintenance: off` in its `## Local conventions` code block (on the wiki's `Schema` page, or landing page if it has no `Schema` page).

Optional config keys in `~/.config/notion-cli/wiki.json`:
- `registry`: registry Index page ID (overridden by `NOTION_WIKI_REGISTRY`)
- `extra`: private wikis kept outside the shared registry (`[{"name", "index", "log", "schema"}]`)
- `approvers`: list of Notion user IDs (`notion-cli users`) permitted to approve level 3 proposals on the `Maintenance` page

See [docs/setup.md](docs/setup.md) for first-time Notion setup, [docs/notion-cli.md](docs/notion-cli.md) for the full command reference, and `skills/wiki/SKILL.md` for the portable agent skill.

## Testing & Adding New Tools

Every new tool added to this repository follows four conventions (and needs no installer change):

1. Manifest in `tools/<service>-cli/tool.json` (`id`, `summary`, `version`, `files_sha256`, `bin`, `files`, `skills`, `docs`, `required_python`, `setup_steps`, `check_command`). When a file in `files` or `skills` changes, raise `version` and update `files_sha256`. `./install.sh --check` fails until you do, and prints the new hash.
2. Executable launcher in `bin/<service>-cli` (`chmod 755`, `--help` and `--json` support, `auth-check` subcommand that never prints secrets) and package code under `src/<service>_cli/`.
3. Usage reference in `docs/<service>-cli.md`.
4. Offline `$0` unit tests in `tests/test_<service>_cli.py`.

Run all checks locally:

```bash
./install.sh --check
python3 -m unittest discover -s tests -v
```
