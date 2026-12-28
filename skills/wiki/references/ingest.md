# Ingest Reference

Load this file when filing durable session results into a Notion wiki.

## Before writing

1. Confirm the session produced durable knowledge (shipped fix, ADR-worthy choice, new component or runbook, or drift fix). Skip trivial Q&A.
2. Propose which wiki and pages you will update, then wait for a yes (unless the user pre-approved a close-out).
3. Check the wiki's local conventions from `notion-cli wiki orient "<name>"`.
   - If `log: retired`, do not write to the Notion Log; follow the routing hint in Local conventions (for example, write a session file in the repository).
4. Verify every commit SHA, PR number, date, and metric from live tool output right before writing. Never write tokens, secrets, or client data.

## Write sequence

1. **Update owning pages first.**
   - Read the page with `notion-cli read <page_id> --ids` before editing.
   - Make targeted edits (`update-block`, `append --after <block_id>`, `add-row`). Never rewrite an entire page to change one line.
   - Bump `*Last updated: YYYY-MM-DD*` and add new references to `## Sources`.
   - When a new fact, plan, or decision replaces an older one, update or mark the older page in the same write.
   - If the update touches more than 5 pages, write one `Session` page instead of scattering edits, and link it from the Log and Index.
2. **Decisions (ADRs) are append-only.**
   - Number decisions (`ADR-001`, `ADR-002`, ...).
   - Cite the specific source behind each option considered.
   - Never delete a decision. To supersede one, add a forward pointer callout at the top and mark its Index row superseded.
3. **Create new pages only when warranted.**
   - Populate every new page immediately when creating it (`notion-cli create <parent_id> "Title" --file page.md --json`). Never leave an empty shell.
   - Include standard header fields: `Type`, `Maintainer`, `Last updated`, `Status` (`Current`, `Stale`, or `Deprecated`), and `Sources`.
   - Never edit `Raw Sources` pages; cite them instead. Never copy L3 database status tables into wiki pages; link the database.
4. **Update the Index.**
   - Add one line per new page, 200 characters or less: `- [Page Title](notion://<id>) — short summary.`
   - Refresh the Index `Last updated` block when changed.
5. **Append one short Log entry.**
   - Write the entry to a file starting with `## YYYY-MM-DD — Short headline` followed by flat bullets.
   - Put detail on the owning page; keep the Log entry under 1,200 characters (the CLI warns above 1,200 and refuses above 2,500 unless `--allow-long`).
   - Run `notion-cli wiki log "<name>" --file entry.md` (use `--dry-run` first if unsure).
   - The CLI handles ordering (`newest-first` / `oldest-first`), month grouping, per-day merging, entry block type, header/callout preservation, `Last updated` bump, and read-back verification.
   - If work spans two wikis, write one focused entry per wiki with a cross-link.

## Formatting and verification

- `notion-cli` natively converts `**bold**`, `` `code` ``, Markdown pipe tables, `> [!CALLOUT] 💡 ...`, `- [ ]` / `- [x]`, and `[Label](notion://<id>)` mentions.
- Put multi-block writes in a file and pass `--file` rather than fragile inline quoting.
- Read back every edited page (and confirm `wiki log` printed the entry with its neighbours) before reporting that the update is filed.
- If `wiki log` prints `maintenance due: <reason>`, finish the user's task, then run `notion-cli wiki tidy "<name>"` and report the result in one line.
- If `wiki log` prints a tidy failure notice, surface all 4 parts to the user and offer to run `notion-cli wiki tidy --failed`.
