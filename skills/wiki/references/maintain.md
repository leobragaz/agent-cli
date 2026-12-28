# Maintenance Reference

Load this file for `wiki health`, `wiki tidy`, consolidation, approval checkboxes, and tidy failure recovery.

## Deterministic maintenance (Level 1)

`wiki health` and `wiki tidy` run pure code with no model calls:

```bash
notion-cli wiki health --all --json
notion-cli wiki tidy --all --dry-run
notion-cli wiki tidy "<name>"
notion-cli wiki tidy --all
notion-cli wiki tidy --failed
```

`wiki tidy` performs only these 6 safe repairs:
1. Archives oldest Log entries when the live Log exceeds 30,000 chars until it is 20,000 chars or less, always keeping at least the newest 5 entries.
2. Moves misplaced dated Log entries into chronological order.
3. Adds missing Index lines for content pages using their first sentence (ignoring archive pages and databases).
4. Moves excess session lines (beyond 10) from the Index `Sessions` section to `Session archive`.
5. Consolidates all archive links onto one `Archive` page with a single link in the Index.
6. Writes `last_tidy` in `Local conventions` (adding a rules block if absent).

Safety guarantees:
- Copies blocks as JSON, verifies recursive block count and content hash, and deletes originals only on an exact match. On mismatch, removes the copy and leaves the live page unchanged.
- Checks each block's `last_edited_time` before deleting; skips blocks edited during the run and leaves `child_page` / `child_database` blocks untouched.
- Acquires `tidy_lock` with read-back check (2-hour TTL).
- Skips wikis with `maintenance: off` or `log: retired`. Reports oversized inline Logs without trimming them.

## Consolidation levels

| Level | Work | Approval |
|---|---|---|
| 1 | All `wiki tidy` repairs | None |
| 2 | Shorten an Index line; add a link; add a lasting fact from the Log to the page that owns it | None. List each change |
| 3 | Merge or split pages; change a status; correct a conflict; replace text | A named approver ticks a box |

## Consolidation workflow

1. Run `notion-cli wiki health --all --json`. If `"clean": true` and no proposals are approved, stop.
2. Pick at most the **3 worst wikis** (highest issue score) and at most **5 items per wiki**. Read only the pages named in the report. Never send private or client wiki content to a model for consolidation (check `maintenance: off`).
3. Verify each lasting fact in entries archived by `tidy` lives on its owning page. If missing, add it (Level 2).
4. If 3 or more Log entries discuss the same subject, update the page that owns that subject (Level 2).
5. For any Level 3 action (merge/split, status change, conflict fix, text replacement), do **not** apply it yet. Write a checkbox proposal on the `Maintenance` page below Wiki Home with:
   - Old text (or current state)
   - Proposed new text
   - Reason and affected page link
6. To check and apply approved Level 3 proposals:
   - Run `notion-cli wiki proposals --approved --json`. A box counts as approved only when checked by a user in `approvers` (`~/.config/notion-cli/wiki.json`).
   - Before replacing text, save the old text on the wiki's `Archive` page.
   - Run `notion-cli wiki compare <old_file> <new_file>`. Nothing (no SHA, PR number, date, amount, or URL) may be missing.
7. Never rewrite a decision (ADR), a Raw Source, or an archive page.
8. Replace the content of the `Maintenance` page on each consolidation run with current sizes, Level 2 changes made, active failures, and open Level 3 proposals. Drop unanswered proposals after 4 weeks.

## Handling tidy failures

When `wiki tidy` fails (exit code `6`), it retries transient network/429/5xx errors once after 60 seconds, then records the failure in both `tidy_failed` (wiki local rules) and `~/.config/notion-cli/tidy-state.json`.

Always show the 4-part message to the user in your next reply:
```text
Wiki tidy failed for: <wiki>.
Reason: <plain reason>.
State: <live page state>
Run it again: notion-cli wiki tidy --failed   (or reply "run it again")
```

Never hide a failure and never tell the user a wiki is tidy when a failure record exists. When the user asks to retry ("run it again"), run `notion-cli wiki tidy --failed` — it resumes from the saved stage, reuses the same archive page, and clears both failure records once clean.
