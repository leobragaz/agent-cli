# Agent Installation Instructions

Follow these steps whenever a user asks to install or set up tools from this repository.

## Procedure

1. **Inspect the install plan first.** Run:
   ```bash
   ./install.sh --plan --json
   ```
   Read `tools`, `agents`, `installed`, `questions`, and `next_command_template` from the JSON output. Do not install anything before the user answers.

2. **Ask both questions and wait for the user's answers.**
   - Question 1: `Which tools do you want to install?`
   - Question 2: `Which agents should use them?`
   - Use your native multiple-choice question tool if you have one. If you do not have a question tool, print a numbered list and wait for the user's reply.
   - Select nothing in advance. Do not pre-select defaults.
   - Mark every tool that is already installed (for example, `(installed: 1.1.0)` or `(installed: legacy)`) and every agent that is already wired.
   - Check whether another repository manages any detected agent or profile. Inspect `agents[].instructions_file` and `agents[].skills_dir` from `--plan --json` (for example, check with `ls -la` / `readlink` whether a file or directory is symlinked into another repo, or lives inside another git repository). If another repo manages a profile, tell the user which profile it is and suggest that they do not select it.
   - If `agents` in `--plan --json` is empty (or missing an agent the user wants to set up for the first time), note that built-in agent IDs are `claude`, `agy`, `hermes`, and `codex` (in addition to `hermes:<profile>`, `custom:<path>`, and `none`).
   - If your question tool limits the number of options per question, split the options into groups and ask across multiple prompts so every tool and every detected agent or profile is shown.
   - If only one tool exists in the plan, offer `Install` and `Skip` for Question 1.
   - Never choose for the user. If the user does not answer, skips all tools, or cancels, install nothing and stop.

3. **Run the installer with the user's exact answers.**
   ```bash
   ./install.sh --tools <comma-separated-tool-ids> --agents <comma-separated-agent-ids>
   ```
   - Use `--agents none` when the user chooses CLI-only.
   - Use `custom:<path>` when the user specifies a custom agent directory.

4. **Report the result.** Tell the user:
   - What tools and skills were installed, and their paths.
   - Any skills that were skipped because they already existed or were modified locally.
   - The check command output printed by `./install.sh` (the installer runs each tool's check command automatically; do not assume `~/.local/bin` is already on `PATH`).
   - Any manual step left for the user to run in their own terminal (such as adding `~/.local/bin` to `PATH` or configuring a missing API token), and point them to [docs/setup.md](docs/setup.md) for full Notion integration, token, and wiki registry setup.

## Safety Rules

- Never ask for a token, API key, or secret in chat.
- Never print a token or secret.
- Never modify an agent's permissions or approval settings.
- Never overwrite skills that another source manages or that the user edited.
- Only run non-interactive installs (`--tools ... --agents ...`) after the user explicitly answers both questions.
