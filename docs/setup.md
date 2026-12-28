# Setup Guide (`notion-cli`)

Follow this guide in your own terminal after installing `notion-cli` with `./install.sh`.

> **Important:** Never paste your Notion token into an AI agent chat, prompt, or shared file. Run the token storage commands below directly in your own terminal.

## 1. Create an Internal Connection

Notion now calls an integration a **connection**. The names below come from Notion's [internal connections guide](https://developers.notion.com/guides/get-started/internal-connections).

> **Prerequisite:** You must be a **Workspace Owner**. If you are not, ask an owner to create the connection for you.

1. Open the [Developer portal](https://app.notion.com/developers/connections). In the **Build** section, select **Internal connections**.
2. Select **Create a new connection**. Enter a name (for example, `notion-cli`) and choose your workspace.
3. If you see **Token expiration**, note your choice. With **No expiration**, the token stays valid until you replace it. With any other choice, `notion-cli` stops with a `401` error when the token expires, and you must store a new one.
4. Open the **Configuration** tab and turn on these capabilities:
   - Content: **Read content**, **Update content** and **Insert content**. Wikis need all three.
   - Comments: **Read comments** and **Insert comments**. Only the comment commands need them.
   - User: **user information without email addresses**. Choose the option with email addresses only if you look up people by email.
5. Keep this tab open. It shows the **API token** (it starts with `ntn_`; older tokens start with `secret_`). You copy it in step 3 of this guide.

## 2. Connect It to Your Top Page

A new connection cannot open any page. Give it one top page, and it can also open every page and database below that page.

1. Open the top page in Notion. To use a team wiki, open the team's `Wiki Home`. To create a new one, open the page that will hold it.
2. Open the **`•••`** menu at the top right. Select **Connections** (it can be under **More**), then **Add connection**.
3. Search for your connection, select it and confirm.

You can also do this in the Developer portal: open the connection, then **Content access** → **Edit access**.

To use a page that is not below the top page, do this step again on that page. Use the same connection.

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

If you press Enter without a token, the command writes no file and shows no message. Run it again.

`notion-cli` looks for the token in this order:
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
   OK | source=keychain:NOTION_TOKEN | bot=<connection-name> (<bot-uuid>)
   ```
   When using `~/.config/notion-cli/env` (on Linux, or on macOS without a Keychain entry), `source` shows `env-file:~/.config/notion-cli/env`. Note that on macOS, an existing Keychain entry takes precedence over `~/.config/notion-cli/env`.

2. **Optional — only needed for `notion-cli wiki` commands:** point `notion-cli` at a wiki registry (the `Index` page inside `Wiki Home` that lists all wikis). Copy the page link in Notion via **`•••`** → **Copy link** (or from your browser address bar); both commands accept a full Notion URL or a 32-character page ID.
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
| **404 (`object_not_found`)** | The connection cannot open that page or database, or the page ID is wrong. | Do step 2 again for the top page above it. Then check the ID. |
| **401 (`unauthorized`)** | The token is wrong, expired or replaced. | Copy the **API token** from the **Configuration** tab. Store it again (step 3) and run `notion-cli auth-check`. |
| **No registry (`Error: wiki registry is not configured`)** | `~/.config/notion-cli/wiki.json` has no `registry` ID and `NOTION_WIKI_REGISTRY` is unset. | Run `notion-cli wiki use <registry-page-id-or-url>` for a team registry, or `notion-cli wiki init-home <parent-page-id-or-url>` to create a new one (either accepts a page ID or full Notion URL). |
| **Missing token (`Error: Notion token not found...`)** | No token is stored in any supported source, or `~/.config/notion-cli/env` has an empty `NOTION_TOKEN=` value. | Run Step 3 in your own terminal, then re-run `notion-cli auth-check`. |
| **403 (`restricted_resource`)** | The connection does not have a capability that the command needs. The error message can also name a workspace block limit. | Turn on the capability in the **Configuration** tab (step 1) and try again. |
| **Network error (`Network error on GET /users/me: ...`)** | Your machine cannot reach `api.notion.com` (offline, DNS, firewall, or proxy issue). A proxy can also put `403 Forbidden` in this message. | Check network connectivity and proxy settings, then retry `notion-cli auth-check`. |
| **`command not found` (`notion-cli: command not found` or `command not found: notion-cli`)** | `~/.local/bin` is not in your shell `PATH`. | Add `export PATH="$HOME/.local/bin:$PATH"` to `~/.zshrc` or `~/.bashrc` and open a new shell (or run `~/.local/bin/notion-cli`). |
