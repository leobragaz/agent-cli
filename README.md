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
```

Ensure `~/.local/bin` is on your `PATH`, store credentials in macOS Keychain, and verify connectivity:

```bash
security add-generic-password -U -a "$USER" -s "NOTION_TOKEN" -w
~/.local/bin/notion-cli auth-check
```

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
