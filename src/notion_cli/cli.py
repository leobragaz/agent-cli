"""CLI argument parser and main entrypoint."""

from __future__ import annotations

import argparse

from notion_cli import commands
from notion_cli.wiki import commands as wiki_commands
from notion_cli.wiki import consolidation as wiki_consolidation
from notion_cli.wiki import health as wiki_health
from notion_cli.wiki import tidy as wiki_tidy

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="notion-cli", description="Unified CLI for Notion wikis, tasks, and sprints")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_auth = sub.add_parser("auth-check", help="Verify Notion token resolution and API connectivity (never prints secrets)")
    p_auth.add_argument("--json", action="store_true")
    p_auth.set_defaults(func=commands.cmd_auth_check)

    p_users = sub.add_parser("users", help="List workspace users (for Assignee or @mentions)")
    p_users.add_argument("--query", help="Filter by name or email substring")
    p_users.add_argument("--json", action="store_true")
    p_users.set_defaults(func=commands.cmd_users)

    p_schema = sub.add_parser("schema", help="Inspect a database's properties and status/select options")
    p_schema.add_argument("db_id", help="Notion database ID or URL")
    p_schema.add_argument("--json", action="store_true")
    p_schema.set_defaults(func=commands.cmd_schema)

    p_search = sub.add_parser("search", help="Search pages and databases")
    p_search.add_argument("query", nargs="?", default="", help="Search query")
    p_search.add_argument("--type", choices=["page", "database"], help="Filter object type")
    p_search.add_argument("--limit", type=int, default=20)
    p_search.add_argument("--json", action="store_true")
    p_search.set_defaults(func=commands.cmd_search)

    p_read = sub.add_parser("read", help="Read a page as clean Markdown with links/mentions")
    p_read.add_argument("page_id", help="Notion page ID or URL")
    p_read.add_argument("--ids", action="store_true", help="Prefix each block with its block ID")
    p_read.add_argument("--depth", type=int, default=2, help="Max nested block depth (default 2)")
    p_read.add_argument("--section", help="Render only the section under this heading")
    p_read.add_argument("--max-chars", type=int, help="Cap rendered Markdown length with an explicit notice")
    p_read.add_argument("--json", action="store_true", help="Emit JSON with metadata, properties, and markdown")
    p_read.set_defaults(func=commands.cmd_read)

    p_info = sub.add_parser("page-info", help="Show page metadata and properties (title, URL, status, relations)")
    p_info.add_argument("page_id", help="Notion page ID or URL")
    p_info.add_argument("--props", action="store_true", help="Always print all non-empty properties")
    p_info.add_argument("--json", action="store_true")
    p_info.set_defaults(func=commands.cmd_page_info)

    p_get = sub.add_parser("get-block", help="Inspect raw JSON for a single block")
    p_get.add_argument("block_id", help="Notion block ID")
    p_get.set_defaults(func=commands.cmd_get_block)

    p_upd = sub.add_parser("update-block", help="Surgically update a single block in place")
    p_upd.add_argument("block_id", help="Notion block ID")
    g_upd = p_upd.add_mutually_exclusive_group(required=False)
    g_upd.add_argument("--text", help="Replacement text (supports inline links, notion:// mentions, **bold**, `code`)")
    g_upd.add_argument("--file", help="Read replacement text from file")
    g_upd.add_argument("--stdin", action="store_true", help="Read replacement text from stdin")
    g_upd.add_argument("--json", help="Raw PATCH JSON payload for the block")
    p_upd.add_argument("--checked", choices=["true", "false"], help="For to_do blocks (can be used alone or with --text)")
    p_upd.set_defaults(func=commands.cmd_update_block)

    p_del = sub.add_parser("delete-block", help="Archive/delete a single block by ID")
    p_del.add_argument("block_id", help="Notion block ID")
    p_del.set_defaults(func=commands.cmd_delete_block)

    p_query = sub.add_parser("query", help="Query a Notion database (supports --all pagination and --json)")
    p_query.add_argument("db_id", help="Notion database ID or URL")
    p_query.add_argument("--filter", help="JSON filter object")
    p_query.add_argument("--sorts", help="JSON sorts array")
    p_query.add_argument("--limit", type=int, default=25)
    p_query.add_argument("--all", action="store_true", help="Paginate through all rows in the database")
    p_query.add_argument("--json", action="store_true")
    p_query.set_defaults(func=commands.cmd_query)

    p_create = sub.add_parser("create", help="Create a child page or a database row (--db)")
    p_create.add_argument("parent_id", help="Parent page ID/URL (or database ID/URL with --db)")
    p_create.add_argument("title", help="Page/row title")
    p_create.add_argument("--db", action="store_true", help="Create a row in database parent_id")
    p_create.add_argument("--title-prop", help="Database title property name (auto-detected if omitted)")
    p_create.add_argument("--props", help="JSON object of additional database properties")
    p_create.add_argument("--body", default="", help="Initial Markdown body")
    p_create.add_argument("--file", help="Read initial Markdown body from file")
    p_create.add_argument("--stdin", action="store_true", help="Read initial Markdown body from stdin")
    p_create.add_argument("--json", action="store_true")
    p_create.set_defaults(func=commands.cmd_create)

    p_append = sub.add_parser("append", help="Append or prepend Markdown blocks (optionally --after a block ID)")
    p_append.add_argument("page_id", help="Target page or parent block ID")
    g_app = p_append.add_mutually_exclusive_group(required=True)
    g_app.add_argument("--text", help="Markdown content to append")
    g_app.add_argument("--file", help="Read Markdown content from file")
    g_app.add_argument("--stdin", action="store_true", help="Read Markdown content from stdin")
    g_app.add_argument("--json", help="Raw JSON array of Notion block objects")
    g_pos = p_append.add_mutually_exclusive_group()
    g_pos.add_argument("--after", help="Insert immediately after this sibling block ID")
    g_pos.add_argument("--prepend", action="store_true", help="Insert at top of page (uses Notion-Version 2026-03-11)")
    p_append.set_defaults(func=commands.cmd_append)

    p_row = sub.add_parser("add-row", help="Append a table_row to an existing Notion table block")
    p_row.add_argument("table_id", help="Table block ID")
    p_row.add_argument("--after", help="Insert immediately after this table_row block ID")
    p_row.add_argument("cells", nargs="+", help="Cell values (supports inline links and notion:// mentions)")
    p_row.set_defaults(func=commands.cmd_add_row)

    p_status = sub.add_parser("set-status", help="Update a row's Status (with read-back verification + optional comment)")
    p_status.add_argument("page_id", help="Notion page/task ID or URL")
    p_status.add_argument("status", help="Target status (e.g. 'To do', 'In progress', 'On hold', 'In review', 'Done')")
    p_status.add_argument("--prop", default="Status", help="Status property name (default: Status)")
    p_status.add_argument("--comment", help="Optional verified comment text")
    p_status.add_argument("--comment-file", help="Optional verified comment from file")
    p_status.add_argument("--mention", help="Optional user name/email/UUID to @mention at start of comment")
    p_status.add_argument("--truncate-comment", action="store_true", help="Truncate >1800-char comment into 1 post instead of multi-part")
    p_status.add_argument("--json", action="store_true")
    p_status.set_defaults(func=commands.cmd_set_status)

    p_props = sub.add_parser("update-props", help="Update multiple page properties or archive/unarchive (with read-back)")
    p_props.add_argument("page_id", help="Notion page/task ID or URL")
    p_props.add_argument("--set", action="append", help="Property assignment Key=Value (repeatable)")
    p_props.add_argument("--props", help="JSON object of property assignments")
    g_arch = p_props.add_mutually_exclusive_group()
    g_arch.add_argument("--archive", action="store_true", help="Archive (trash) the page/row")
    g_arch.add_argument("--unarchive", action="store_true", help="Unarchive the page/row")
    p_props.add_argument("--json", action="store_true")
    p_props.set_defaults(func=commands.cmd_update_props)

    p_comment = sub.add_parser("comment", help="Post a comment on a page (auto-splits >1800 chars & verifies read-back)")
    p_comment.add_argument("page_id", help="Notion page ID or URL")
    g_com = p_comment.add_mutually_exclusive_group(required=True)
    g_com.add_argument("--text", help="Comment text (supports inline links, **bold**, `code`, notion://user/<id>)")
    g_com.add_argument("--file", help="Read comment text from file")
    g_com.add_argument("--stdin", action="store_true", help="Read comment text from stdin")
    p_comment.add_argument("--mention", help="Optional user name/email/UUID to @mention at start of comment")
    p_comment.add_argument("--truncate", action="store_true", help="Truncate >1800 chars instead of splitting into parts")
    p_comment.add_argument("--json", action="store_true")
    p_comment.set_defaults(func=commands.cmd_comment)

    p_comments = sub.add_parser("comments", help="List comments on a page (shows user mention spans)")
    p_comments.add_argument("page_id", help="Notion page ID or URL")
    p_comments.add_argument("--limit", type=int, default=0, help="Show only the newest N comments")
    p_comments.add_argument("--json", action="store_true")
    p_comments.set_defaults(func=commands.cmd_comments)

    # Wiki federation subcommands
    p_wiki = sub.add_parser("wiki", help="Read, update, initialize, and maintain federated Notion wikis")
    wsub = p_wiki.add_subparsers(dest="wiki_cmd", required=True)

    pw_use = wsub.add_parser("use", help="Verify a registry page and save its ID in ~/.config/notion-cli/wiki.json")
    pw_use.add_argument("registry_page", help="Registry Index page ID or URL")
    pw_use.add_argument("--json", action="store_true")
    pw_use.set_defaults(func=wiki_commands.cmd_wiki_use)

    pw_list = wsub.add_parser("list", help="List registered and extra wikis")
    pw_list.add_argument("--json", action="store_true")
    pw_list.set_defaults(func=wiki_commands.cmd_wiki_list)

    pw_orient = wsub.add_parser("orient", help="Print local rules, newest Log entries, and clipped Index for one wiki")
    pw_orient.add_argument("name", help="Wiki name")
    pw_orient.add_argument("--entries", type=int, default=5, help="Number of newest Log entries (default 5)")
    pw_orient.add_argument("--full", action="store_true", help="Do not clip Index lines or truncate output")
    pw_orient.add_argument("--json", action="store_true")
    pw_orient.set_defaults(func=wiki_commands.cmd_wiki_orient)

    pw_recent = wsub.add_parser("recent", help="Print newest Log entries across one or more wikis")
    pw_recent.add_argument("names", nargs="*", help="Wiki names (default: all wikis)")
    pw_recent.add_argument("--entries", type=int, default=1, help="Number of newest entries per wiki (default 1)")
    pw_recent.add_argument("--json", action="store_true")
    pw_recent.set_defaults(func=wiki_commands.cmd_wiki_recent)

    pw_log = wsub.add_parser("log", help="Safely insert a dated entry into a wiki Log")
    pw_log.add_argument("name", help="Wiki name")
    g_wlog = pw_log.add_mutually_exclusive_group(required=True)
    g_wlog.add_argument("--file", help="Path to Markdown entry file")
    g_wlog.add_argument("--stdin", action="store_true", help="Read Markdown entry from stdin")
    g_wlog.add_argument("--text", help="Inline Markdown entry text")
    pw_log.add_argument("--dry-run", action="store_true", help="Print planned insert without modifying Notion")
    pw_log.add_argument("--allow-long", action="store_true", help="Allow entries over 2,500 characters")
    pw_log.add_argument("--json", action="store_true")
    pw_log.set_defaults(func=wiki_commands.cmd_wiki_log)

    pw_inith = wsub.add_parser("init-home", help="Create Wiki Home (Index, Log, Schema) and run wiki use")
    pw_inith.add_argument("parent", help="Parent Notion page ID or URL")
    pw_inith.add_argument("--title", default="Wiki Home", help="Home page title (default: Wiki Home)")
    pw_inith.add_argument("--json", action="store_true")
    pw_inith.set_defaults(func=wiki_commands.cmd_wiki_init_home)

    pw_init = wsub.add_parser("init", help="Create a new wiki (Index, Log, Schema) and register it last")
    pw_init.add_argument("name", help="New wiki name")
    pw_init.add_argument("--type", required=True, help="Wiki type (e.g. Product, Service · Product, Practice)")
    pw_init.add_argument("--scope", required=True, help="One-line scope description")
    pw_init.add_argument("--parent", help="Parent Notion page ID or URL (default: Wiki Home)")
    pw_init.add_argument("--maintainer", default="Shared", help="Maintainer label (default: Shared)")
    pw_init.add_argument("--json", action="store_true")
    pw_init.set_defaults(func=wiki_commands.cmd_wiki_init)

    pw_check = wsub.add_parser("check", help="Read-only check that landing, Index, Log, and first Index link open")
    pw_check.add_argument("names", nargs="*", help="Wiki names (default: all wikis)")
    pw_check.add_argument("--json", action="store_true")
    pw_check.set_defaults(func=wiki_commands.cmd_wiki_check)

    pw_health = wsub.add_parser("health", help="Read-only budget and hygiene audit across wikis")
    pw_health.add_argument("names", nargs="*", help="Wiki names to check")
    pw_health.add_argument("--all", action="store_true", help="Check all wikis (skipping maintenance: off)")
    pw_health.add_argument("--full", action="store_true", help="Force full page check instead of incremental")
    pw_health.add_argument("--json", action="store_true")
    pw_health.set_defaults(func=wiki_health.cmd_wiki_health)

    pw_tidy = wsub.add_parser("tidy", help="Deterministic, verified maintenance for Logs, Indexes, and Archives")
    pw_tidy.add_argument("name", nargs="?", help="Single wiki name")
    pw_tidy.add_argument("--all", action="store_true", help="Tidy all eligible wikis")
    pw_tidy.add_argument("--failed", action="store_true", help="Retry only wikis with recorded tidy failures")
    pw_tidy.add_argument("--dry-run", action="store_true", help="Print planned repairs with zero Notion writes")
    pw_tidy.add_argument("--json", action="store_true")
    pw_tidy.set_defaults(func=wiki_tidy.cmd_wiki_tidy)

    pw_cmp = wsub.add_parser("compare", help="List SHAs, PRs, dates, amounts, and URLs in old text missing from new text")
    pw_cmp.add_argument("old", help="Old text file path or Notion page ID")
    pw_cmp.add_argument("new", help="New text file path or Notion page ID")
    pw_cmp.add_argument("--json", action="store_true")
    pw_cmp.set_defaults(func=wiki_consolidation.cmd_wiki_compare)

    pw_prop = wsub.add_parser("proposals", help="Read approval checkboxes on the Maintenance page")
    pw_prop.add_argument("--approved", action="store_true", help="Show only boxes ticked by a configured approver")
    pw_prop.add_argument("--page", help="Override Maintenance page ID")
    pw_prop.add_argument("--json", action="store_true")
    pw_prop.set_defaults(func=wiki_consolidation.cmd_wiki_proposals)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()
    if args.cmd == "update-block" and not (args.text or args.file or args.stdin or args.json or args.checked):
        parser.error("update-block requires one of --text, --file, --stdin, --json, or --checked")
    args.func(args)
