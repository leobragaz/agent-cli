# Create and Setup Reference

Load this file for first-time setup or creating a new wiki or wiki page.

## First-time setup

For full step-by-step instructions (creating a Notion connection, required capabilities, connecting a top page, storing the token on macOS/Linux, and troubleshooting `404`/`401`/no-registry errors), see the [setup guide](https://github.com/leobragaz/agent-cli/blob/main/docs/setup.md).

1. Store a Notion API token in one of the supported locations (resolved in this order):
   - Environment variable `NOTION_TOKEN` (or `NOTION_API_TOKEN`)
   - File path in `SA_DISPATCH_NOTION_ENV`
   - macOS Keychain generic password (`service="NOTION_TOKEN"`)
   - Fallback file `~/.config/notion-cli/env` (`NOTION_TOKEN=...`)
2. Verify connectivity without printing secrets:
   ```bash
   notion-cli auth-check
   ```
3. Point the CLI at an existing registry page (Wiki Home ▸ Index):
   ```bash
   notion-cli wiki use <registry-page-id-or-url>
   ```
   Or bootstrap a brand-new Wiki Home below a parent page:
   ```bash
   notion-cli wiki init-home <parent-page-id-or-url>
   ```
4. Optional config in `~/.config/notion-cli/wiki.json`:
   - `registry`: registry Index page ID (overridden by `NOTION_WIKI_REGISTRY`)
   - `extra`: private wikis kept outside the shared registry (`[{"name", "index", "log", "schema"}]`)
   - `approvers`: Notion user IDs allowed to approve level 3 maintenance proposals (`notion-cli users`)
5. Confirm every configured wiki opens:
   ```bash
   notion-cli wiki check
   ```

## Creating a new wiki

Before creating a new wiki, run `notion-cli wiki list` and check whether an existing wiki already covers the subject. If one does, add pages inside that wiki instead of creating a new wiki.

When a genuinely new wiki is needed:

```bash
notion-cli wiki init "<Name>" --type "<Type>" --scope "<One-line scope>" [--parent <page_id>] [--maintainer "<Name>"]
```

- Standard types: `Product`, `Service · <product>`, `Practice`, `Clients`, `Company`.
- `wiki init` creates the landing page, `Index`, `Log`, and `Schema` (with a default `Local conventions` block), then appends the registry row last.
- If a step fails mid-way, the CLI prints every created page ID and the exact next command. Re-running `wiki init` will not create a duplicate wiki.
- Populate initial content pages right away; do not leave empty placeholder pages.

## Local conventions block

Place a `## Local conventions` section on the wiki's `Schema` page (or its landing page if it has no `Schema` page). Every key is optional; the first option listed is the default:

```text
wiki-rules: 1
index: page | inline
log: page | inline | retired
log_order: newest-first | oldest-first
log_group: none | month
log_entry: heading_2 | heading_3 | paragraph
log_day: per-session | per-day
maintenance: auto | off
```

Optional overrides: custom budget keys such as `budget_log: 40000`. Short routing hints may follow the code block.

## Standard page template

Populate every new page when you create it (`notion-cli create <parent_id> "<Title>" --file page.md --json`):

```markdown
# Page Title

*Type: [Concept | Component | Agent | Decision | Runbook | Session]*
*Maintainer: [Name | Shared]*
*Last updated: YYYY-MM-DD*
*Status: [Current | Stale | Deprecated]*

## Sources
- Links to raw docs, PRs, tickets, or related wiki pages

## Body
Clear, durable content. Keep ticket status in operational databases and link them.

## See also
- [Related Page](notion://<page_id>)
```

After creating a page, add one Index line (200 characters or less), log the creation if significant, and read both pages back before reporting completion.
