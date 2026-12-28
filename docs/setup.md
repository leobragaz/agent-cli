# Setup Guide (`notion-cli`)

Follow this guide in your own terminal after installing `notion-cli` with `./install.sh`.

> **Important:** Never paste your Notion token into an AI agent chat, prompt, or shared file. Run the token storage commands below directly in your own terminal.

## 1. Create a Notion Internal Integration

> **Prerequisite:** Creating an internal integration in a team workspace requires **Workspace Owner** permissions. If you do not see **New integration**, ask a workspace owner to create it for you.

1. Open [Notion Integrations](https://www.notion.so/profile/integrations) (or in Notion go to **Settings** → **Connections** → **Develop or manage integrations**).
2. Select **New integration**, choose **Internal**, give it a name (for example, `notion-cli`), and pick your workspace.
3. Open **Configuration** → **Capabilities** and enable:
   - **Content Capabilities**: **Read content**, **Update content**, **Insert content** (required for reading, creating, and editing pages and wikis)
   - **Comment Capabilities**: **Read comments**, **Insert comments** (required for reading and posting page comments)
   - **User Capabilities**: **Read user information without email addresses** is enough for most setups (choose **Read user information including email addresses** only if you match users by email)
4. Save the integration, click **Show** on the **Internal Integration Secret** field, and copy the secret (starts with `ntn_`).

## 2. Connect the Integration to Your Top Page

> **Prerequisite:** You need **Full access** on a page to connect an integration to it.

Internal integrations start with zero workspace access. Connect the integration once to your top-level page so every nested page inherits access automatically:

1. Open the top-level page in Notion (for example, your team's existing `Wiki Home` page, or the parent page where you will create a new `Wiki Home`).
2. Click the **`...`** menu in the top-right corner of the page.
3. Select **Connections** → **Connect to** (or **Add connections**), then choose your integration and confirm. (You can also assign access from the **Content access** tab of the integration settings.)

Child pages and databases under that top page inherit access automatically. You do not need to connect each child page separately. Pages outside that top page (such as private pages or separate top-level pages) do not inherit access and must be connected separately if you want `notion-cli` to reach them.

## 3. Store the Token Securely

First make sure `~/.local/bin` is on your `PATH`:

```bash
export PATH="$HOME/.local/bin:$PATH"
```

Add that line to `~/.zshrc` or `~/.bashrc` if `command -v notion-cli` prints nothing in a new shell.

Store the token in your own terminal (never in an agent chat):

### macOS (Keychain, recommended)

```bash
security add-generic-password -U -a "$USER" -s "NOTION_TOKEN" -w
```

macOS prompts for the secret without echoing it.

### Linux (or macOS without Keychain)

This command works in both `bash` and `zsh`, hides input as you type, rejects an empty token, and restricts `~/.config/notion-cli/env` to mode `600`:

```bash
mkdir -p ~/.config/notion-cli && chmod 700 ~/.config/notion-cli
(umask 077; trap 'stty echo 2>/dev/null' EXIT; printf 'Notion token: '; stty -echo 2>/dev/null || true; read -r token && printf '\n' && [ -n "$token" ] && printf 'NOTION_TOKEN=%s\n' "$token" > ~/.config/notion-cli/env && chmod 600 ~/.config/notion-cli/env)
```

`notion-cli` resolves tokens in this order:
1. Process environment variables (`NOTION_TOKEN`, `NOTION_API_TOKEN`, `NOTION_READONLY_TOKEN`)
2. File pointed to by `SA_DISPATCH_NOTION_ENV` (optional automation env file)
3. macOS Keychain generic password (`service="NOTION_TOKEN"` or `"NOTION_API_TOKEN"`)
4. Local env files (`~/.config/notion-cli/env`, plus optional Hermes fallbacks `~/.hermes/profiles/builder/.env` and `~/.hermes/.env`)

## 4. Verify Auth and Configure Your Wiki Registry

1. Verify token resolution and API connectivity without printing any secret:
   ```bash
   notion-cli auth-check
   ```
   Expected output:
   ```text
   OK | source=keychain:NOTION_TOKEN | bot=<integration-name> (<bot-uuid>)
   ```
   When using `~/.config/notion-cli/env` (on Linux, or on macOS without a Keychain entry), `source` shows `env-file:~/.config/notion-cli/env`. Note that on macOS, an existing Keychain entry takes precedence over `~/.config/notion-cli/env`.

2. **Optional — only needed for `notion-cli wiki` commands:** point `notion-cli` at a wiki registry (the `Index` page inside `Wiki Home` that lists all wikis). Copy the page link in Notion via **`...`** → **Copy link** (or from your browser address bar); both commands accept a full Notion URL or a 32-character page ID.
   - **Join an existing team registry** (pass your team's `Wiki Home ▸ Index` page URL or ID):
     ```bash
     notion-cli wiki use <registry-page-id-or-url>
     ```
   - **Create a brand-new `Wiki Home`** under any connected parent page (creates `Wiki Home`, `Index`, `Log`, and `Schema`, then saves the registry ID to `~/.config/notion-cli/wiki.json`):
     ```bash
     notion-cli wiki init-home <parent-page-id-or-url>
     ```

3. If you configured a wiki registry, confirm it opens cleanly:
   ```bash
   notion-cli wiki list
   notion-cli wiki check
   ```

## 5. Common Errors

| Error | Cause | Fix |
| :--- | :--- | :--- |
| **404 (`object_not_found`)** | The page or database is not connected to your integration, or the page ID is wrong. | Open the top parent page in Notion, click **`...`** → **Connections**, and connect your integration. Child pages inherit access automatically. |
| **401 (`unauthorized`)** | The token is invalid, revoked, or has extra quotes or whitespace. | Copy the Internal Integration Secret (`ntn_...`) again, re-save it in Keychain or `~/.config/notion-cli/env`, and re-run `notion-cli auth-check`. |
| **No registry (`Error: wiki registry is not configured`)** | `~/.config/notion-cli/wiki.json` has no `registry` ID and `NOTION_WIKI_REGISTRY` is unset. | Run `notion-cli wiki use <registry-page-id-or-url>` for a team registry, or `notion-cli wiki init-home <parent-page-id-or-url>` to create a new one (either accepts a page ID or full Notion URL). |
| **Missing token (`Error: Notion token not found...`)** | No token is stored in any supported source, or `~/.config/notion-cli/env` has an empty `NOTION_TOKEN=` value. | Run Step 3 in your own terminal, then re-run `notion-cli auth-check`. |
| **403 (`restricted_resource`)** | The integration is missing a required capability (for example, comments or insert content). | Enable the missing capability under **Configuration** → **Capabilities** in [Notion Integrations](https://www.notion.so/profile/integrations) and retry. |
| **Network error (`Network error on GET /users/me: ...`)** | Your machine cannot reach `api.notion.com` (offline, DNS, firewall, or proxy issue). | Check network connectivity and proxy settings, then retry `notion-cli auth-check`. |
| **`command not found` (`notion-cli: command not found` or `command not found: notion-cli`)** | `~/.local/bin` is not in your shell `PATH`. | Add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc` or `~/.bashrc` and open a new shell (or run `~/.local/bin/notion-cli`). |
