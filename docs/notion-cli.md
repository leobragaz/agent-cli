# `notion-cli` Reference

`bin/notion-cli` is a zero-dependency Python 3 CLI for Notion pages, databases, blocks, properties, and verified comments.

## Credential Resolution Order

`notion-cli` resolves the Notion integration secret in-process without printing it:

1. Process environment variables: `NOTION_TOKEN`, `NOTION_API_TOKEN`, `NOTION_READONLY_TOKEN`
2. File pointed to by `SA_DISPATCH_NOTION_ENV`
3. macOS Keychain generic password under current `$USER` (`service="NOTION_TOKEN"` or `"NOTION_API_TOKEN"`)
4. Fallback local files: `~/.hermes/profiles/builder/.env`, `~/.hermes/.env`

### Recommended macOS Keychain Setup

```bash
security add-generic-password -U -a "$USER" -s "NOTION_TOKEN" -w
notion-cli auth-check
# -> OK | source=keychain:NOTION_TOKEN | bot=<integration-name> (<bot-uuid>)
```

## Subcommands

### Connectivity & Discovery

```bash
notion-cli auth-check [--json]
notion-cli users [--query "Leo"] [--json]
notion-cli search "Comb plan" [--type page|database] [--limit 20] [--json]
notion-cli schema <db_id_or_url> [--json]
```

### Reading Pages & Querying Databases

```bash
# Clean Markdown output (add --ids before surgical block edits)
notion-cli read <page_id_or_url> [--ids] [--depth 2] [--json]

# Metadata & structured property map
notion-cli page-info <page_id_or_url> [--props] [--json]

# Database query (--all paginates past 100 rows automatically)
notion-cli query <db_id_or_url> --all --json
notion-cli query <db_id_or_url> \
  --filter '{"property":"Status","status":{"equals":"To do"}}' \
  --limit 25 --json
```

### Creating & Editing Wiki Content

`notion-cli` converts Markdown headings, bullet/numbered/to-do lists, fenced code blocks, dividers, `> [!CALLOUT] 💡 ...` callouts, Markdown pipe tables (native Notion `table` blocks), `[label](https://...)` links, and `[Title](notion://<page_id>)` / `[@Name](notion://user/<user_id>)` mentions into native Notion blocks.

```bash
# Create a child page under a parent page
notion-cli create <parent_page_id> "Page Title" --file body.md --json

# Create a row in a database
notion-cli create <db_id> "Task Title" --db \
  --props '{"Status":"To do","Priority":"High"}' \
  --file spec.md --json

# Append, insert after a specific block, or prepend to top of page
notion-cli append <page_id> --file section.md
notion-cli append <page_id> --after <block_id> --text "- Inserted bullet"
notion-cli append <page_id> --prepend --file log_entry.md

# Surgical single-block update or archive
notion-cli update-block <block_id> --text "Updated paragraph with [Index](notion://<id>)"
notion-cli update-block <todo_block_id> --checked true
notion-cli delete-block <block_id>

# Append a row to an existing Notion table block
notion-cli add-row <table_block_id> "Col 1" "Col 2" "Col 3"
```

### Verified Task Transitions & Comments

All status, property, and comment writes perform mandatory read-back verification before exiting `0`. Comments longer than `1,800` characters automatically split into numbered `[part k/N]` posts (or single-post truncate with `--truncate` / `--truncate-comment`).

```bash
# Update Status + post a verified @mention comment in one atomic command
notion-cli set-status <task_page_id> "On hold" \
  --mention "Leo" \
  --comment-file reason.md \
  --json

# Multi-property update or archive/unarchive with read-back check
notion-cli update-props <page_id> --set "Status=In review" --set "Priority=High" --json
notion-cli update-props <page_id> --archive

# Standalone verified comments
notion-cli comment <page_id> --mention "Leo" --text "Ready for review."
notion-cli comments <page_id> --limit 5 --json
```
