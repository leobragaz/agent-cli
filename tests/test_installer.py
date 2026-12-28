from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]


def make_temp_repo_with_fake_tool(dest_repo: Path, *, fake_version: str = "1.0.0", fake_check_ok: bool = True) -> None:
    """Copy repo install files + add a second fake tool to prove manifest-driven selection."""
    for rel in ("install.sh", "bin", "src", "skills", "docs", "tools", "installer"):
        src = REPO_ROOT / rel
        if src.is_dir():
            shutil.copytree(
                src,
                dest_repo / rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                dirs_exist_ok=True,
            )
        elif src.is_file():
            shutil.copy2(src, dest_repo / rel)

    # Create second fake tool: fake-cli
    (dest_repo / "bin").mkdir(parents=True, exist_ok=True)
    fake_src_dir = dest_repo / "src" / "fake_cli"
    fake_src_dir.mkdir(parents=True, exist_ok=True)
    (fake_src_dir / "__init__.py").write_text('VERSION = "' + fake_version + '"\n', encoding="utf-8")
    check_body = (
        '        print("OK | fake-cli ready")\n        return\n'
        if fake_check_ok
        else '        print("ERROR: missing FAKE_TOKEN", file=sys.stderr)\n        raise SystemExit(1)\n'
    )
    (fake_src_dir / "main.py").write_text(
        "from __future__ import annotations\n"
        "import sys\n"
        "from fake_cli import VERSION\n\n"
        "def main() -> None:\n"
        '    args = sys.argv[1:]\n'
        '    if "--help" in args or "-h" in args:\n'
        '        print("usage: fake-cli [--version] [auth-check]")\n'
        "        return\n"
        '    if "--version" in args:\n'
        '        print(f"fake-cli {VERSION}")\n'
        "        return\n"
        '    if args[:1] == ["auth-check"]:\n'
        + check_body
        + '    print("fake-cli ok")\n',
        encoding="utf-8",
    )

    fake_bin = dest_repo / "bin" / "fake-cli"
    fake_bin.write_text(
        "#!/usr/bin/env python3\n"
        "from __future__ import annotations\n"
        "import os, sys\n"
        "from pathlib import Path\n"
        'INSTALLED_SRC = ""\n'
        "here = Path(__file__).resolve().parent\n"
        'src = INSTALLED_SRC or str(here.parent / "src")\n'
        "if src not in sys.path:\n"
        "    sys.path.insert(0, src)\n"
        "from fake_cli.main import main\n"
        "main()\n",
        encoding="utf-8",
    )
    fake_bin.chmod(0o755)

    fake_skill = dest_repo / "skills" / "fake-skill"
    fake_skill.mkdir(parents=True, exist_ok=True)
    (fake_skill / "SKILL.md").write_text(
        "---\nname: fake-skill\ndescription: Fake tool skill for tests.\n---\n\n# Fake Skill\n",
        encoding="utf-8",
    )

    (dest_repo / "docs").mkdir(parents=True, exist_ok=True)
    (dest_repo / "docs" / "fake-cli.md").write_text("# fake-cli\n", encoding="utf-8")

    fake_tool_dir = dest_repo / "tools" / "fake-cli"
    fake_tool_dir.mkdir(parents=True, exist_ok=True)
    fake_file_hashes: dict[str, str] = {}
    for rel in ("bin/fake-cli", "src/fake_cli/__init__.py", "src/fake_cli/main.py", "skills/fake-skill/SKILL.md"):
        fake_file_hashes[rel] = hashlib.sha256((dest_repo / rel).read_bytes()).hexdigest()
    h = hashlib.sha256()
    for rel in sorted(fake_file_hashes):
        h.update(f"{rel}\0{fake_file_hashes[rel]}\n".encode("utf-8"))
    manifest = {
        "id": "fake-cli",
        "summary": "Fake test CLI for verifying manifest-driven selection.",
        "version": fake_version,
        "files_sha256": h.hexdigest(),
        "bin": "bin/fake-cli",
        "entry_module": "fake_cli.main",
        "entry_func": "main",
        "files": ["bin/fake-cli", "src/fake_cli"],
        "skills": [{"name": "fake-skill", "path": "skills/fake-skill"}],
        "docs": ["docs/fake-cli.md"],
        "required_python": "3.9",
        "instructions": "Use `fake-cli` when testing multi-tool installs.",
        "setup_steps": ["Set FAKE_TOKEN in your shell before running fake-cli."],
        "check_command": ["auth-check"],
        "token_missing_hint": 'export FAKE_TOKEN="<your-token>"',
    }
    (fake_tool_dir / "tool.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


class TestInstaller(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        make_temp_repo_with_fake_tool(self.repo)

        # Create realistic agent directories in temp HOME
        (self.home / ".claude" / "skills").mkdir(parents=True)
        (self.home / ".claude" / "CLAUDE.md").write_text("# User Claude rules\nKeep this line.\n", encoding="utf-8")
        (self.home / ".gemini" / "config" / "skills").mkdir(parents=True)
        (self.home / ".gemini" / "config" / "rules").mkdir(parents=True)
        (self.home / ".hermes" / "skills").mkdir(parents=True)
        (self.home / ".hermes" / "SOUL.md").write_text("# Default Hermes\n", encoding="utf-8")
        (self.home / ".hermes" / "profiles" / "alpha" / "skills").mkdir(parents=True)
        (self.home / ".hermes" / "profiles" / "alpha" / "SOUL.md").write_text("# Alpha profile\n", encoding="utf-8")
        (self.home / ".hermes" / "profiles" / "beta" / "skills").mkdir(parents=True)
        (self.home / ".hermes" / "profiles" / "beta" / "SOUL.md").write_text("# Beta profile\n", encoding="utf-8")
        (self.home / ".hermes" / "profiles" / ".deleted").mkdir(parents=True)
        (self.home / ".codex" / "skills").mkdir(parents=True)
        (self.home / ".codex" / "AGENTS.md").write_text("# Codex rules\n", encoding="utf-8")

    def tearDown(self):
        self._td.cleanup()

    def run_install(self, *args: str, env_extra: dict[str, str] | None = None, repo: Path | None = None):
        env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "USER": "testuser",
        }
        if env_extra:
            env.update(env_extra)
        r_dir = repo or self.repo
        return subprocess.run(
            [str(r_dir / "install.sh"), *args],
            cwd=str(r_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    def test_plan_json_discovers_tools_agents_profiles_and_questions(self):
        res = self.run_install("--plan", "--json")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)

        tool_ids = [t["id"] for t in data["tools"]]
        self.assertEqual(tool_ids, ["fake-cli", "notion-cli"])

        agent_ids = [a["id"] for a in data["agents"]]
        for expected in ("claude", "agy", "hermes", "hermes:alpha", "hermes:beta", "codex"):
            self.assertIn(expected, agent_ids)
        self.assertNotIn("hermes:.deleted", agent_ids)

        q_prompts = [q["question"] for q in data["questions"]]
        self.assertEqual(
            q_prompts,
            ["Which tools do you want to install?", "Which agents should use them?"],
        )
        self.assertIn("--tools", data["next_command_template"])
        self.assertIn("--agents", data["next_command_template"])

    def test_selective_install_only_selected_tool_and_agents_and_bytecode(self):
        res = self.run_install("--tools", "fake-cli", "--agents", "claude,hermes:alpha")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        # Only fake-cli installed, NOT notion-cli
        fake_launcher = self.home / ".local" / "bin" / "fake-cli"
        self.assertTrue(fake_launcher.is_file())
        self.assertFalse((self.home / ".local" / "bin" / "notion-cli").exists())

        # Runs and prints version
        v = subprocess.run([str(fake_launcher), "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(v.stdout.strip(), "fake-cli 1.0.0")

        # Installed to ~/.local/share/agent-cli/<tool>/<version>/ with compiled bytecode
        ver_dir = self.home / ".local" / "share" / "agent-cli" / "fake-cli" / "1.0.0"
        self.assertTrue(ver_dir.is_dir())
        pycs = list(ver_dir.rglob("*.pyc"))
        self.assertGreater(len(pycs), 0, "Expected compiled .pyc bytecode")

        # Only claude and hermes:alpha wired
        self.assertTrue((self.home / ".claude" / "skills" / "fake-skill" / "SKILL.md").is_file())
        self.assertTrue((self.home / ".hermes" / "profiles" / "alpha" / "skills" / "fake-skill" / "SKILL.md").is_file())
        self.assertFalse((self.home / ".gemini" / "config" / "skills" / "fake-skill").exists())
        self.assertFalse((self.home / ".hermes" / "skills" / "fake-skill").exists())
        self.assertFalse((self.home / ".hermes" / "profiles" / "beta" / "skills" / "fake-skill").exists())
        self.assertFalse((self.home / ".codex" / "skills" / "fake-skill").exists())
        self.assertFalse((self.home / ".agents" / "skills" / "fake-skill").exists())

        # Instructions file backed up and marked block added
        claude_md = (self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("Keep this line.", claude_md)
        self.assertIn("<!-- agent-cli:begin fake-cli -->", claude_md)
        self.assertIn("<!-- agent-cli:end fake-cli -->", claude_md)
        backups = list((self.home / ".local" / "share" / "agent-cli" / "backups").rglob("*.bak"))
        self.assertGreaterEqual(len(backups), 2)

        # installed.json tracks files and hashes
        rec = json.loads((self.home / ".local" / "share" / "agent-cli" / "installed.json").read_text(encoding="utf-8"))
        self.assertIn("fake-cli", rec["tools"])
        self.assertNotIn("notion-cli", rec["tools"])
        self.assertEqual(rec["tools"]["fake-cli"]["version"], "1.0.0")
        self.assertTrue(rec["agents"]["claude"]["skills"]["fake-skill"]["files"])

    def test_repeated_run_idempotent_and_custom_folder(self):
        custom_dir = self.root / "my-agent"
        custom_dir.mkdir()
        (custom_dir / "AGENTS.md").write_text("# Custom Agent\n", encoding="utf-8")

        r1 = self.run_install("--tools", "fake-cli", "--agents", f"claude,agy,codex,custom:{custom_dir}")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        r2 = self.run_install("--tools", "fake-cli", "--agents", f"claude,agy,codex,custom:{custom_dir}")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)

        for md_path in (
            self.home / ".claude" / "CLAUDE.md",
            self.home / ".gemini" / "config" / "rules" / "agent-cli.md",
            self.home / ".codex" / "AGENTS.md",
            custom_dir / "AGENTS.md",
        ):
            text = md_path.read_text(encoding="utf-8")
            self.assertEqual(text.count("<!-- agent-cli:begin fake-cli -->"), 1, f"Duplicate block in {md_path}")
            self.assertEqual(text.count("<!-- agent-cli:end fake-cli -->"), 1, f"Duplicate end in {md_path}")
        self.assertTrue((custom_dir / "skills" / "fake-skill" / "SKILL.md").is_file())

    def test_status_update_rollback_and_remove(self):
        # Install v1.0.0 for both tools on claude
        r1 = self.run_install("--tools", "fake-cli,notion-cli", "--agents", "claude")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)

        # --status --json
        st = self.run_install("--status", "--json")
        self.assertEqual(st.returncode, 0, st.stdout + st.stderr)
        st_data = json.loads(st.stdout)
        self.assertEqual(st_data["tools"]["fake-cli"]["version"], "1.0.0")
        self.assertEqual(st_data["tools"]["notion-cli"]["version"], "1.1.0")

        # Upgrade fake-cli to 2.0.0 via --update
        make_temp_repo_with_fake_tool(self.repo, fake_version="2.0.0")
        up = self.run_install("--update")
        self.assertEqual(up.returncode, 0, up.stdout + up.stderr)
        fake_launcher = self.home / ".local" / "bin" / "fake-cli"
        self.assertEqual(
            subprocess.run([str(fake_launcher), "--version"], capture_output=True, text=True, check=True).stdout.strip(),
            "fake-cli 2.0.0",
        )
        self.assertTrue((self.home / ".local" / "share" / "agent-cli" / "fake-cli" / "1.0.0").is_dir())
        self.assertTrue((self.home / ".local" / "share" / "agent-cli" / "fake-cli" / "2.0.0").is_dir())

        # Rollback fake-cli to 1.0.0
        rb = self.run_install("--rollback", "fake-cli")
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        self.assertEqual(
            subprocess.run([str(fake_launcher), "--version"], capture_output=True, text=True, check=True).stdout.strip(),
            "fake-cli 1.0.0",
        )

        # Remove notion-cli only: fake-cli and user lines remain untouched
        rm = self.run_install("--remove", "notion-cli")
        self.assertEqual(rm.returncode, 0, rm.stdout + rm.stderr)
        self.assertFalse((self.home / ".local" / "bin" / "notion-cli").exists())
        self.assertTrue(fake_launcher.is_file())
        self.assertFalse((self.home / ".claude" / "skills" / "wiki").exists())
        self.assertTrue((self.home / ".claude" / "skills" / "fake-skill" / "SKILL.md").is_file())
        claude_md = (self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("Keep this line.", claude_md)
        self.assertNotIn("agent-cli:begin notion-cli", claude_md)
        self.assertIn("agent-cli:begin fake-cli", claude_md)

    def test_changed_skill_never_overwritten_or_deleted(self):
        r1 = self.run_install("--tools", "fake-cli", "--agents", "claude")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)

        skill_md = self.home / ".claude" / "skills" / "fake-skill" / "SKILL.md"
        skill_md.write_text("# User customized skill\nDo not touch.\n", encoding="utf-8")

        # Update must NOT overwrite modified skill
        make_temp_repo_with_fake_tool(self.repo, fake_version="1.1.0")
        up = self.run_install("--update")
        self.assertEqual(up.returncode, 0, up.stdout + up.stderr)
        self.assertIn("Do not touch.", skill_md.read_text(encoding="utf-8"))
        self.assertIn("fake-skill", up.stdout + up.stderr)

        # Remove must NOT delete modified skill
        rm = self.run_install("--remove", "fake-cli")
        self.assertEqual(rm.returncode, 0, rm.stdout + rm.stderr)
        self.assertTrue(skill_md.is_file())
        self.assertIn("Do not touch.", skill_md.read_text(encoding="utf-8"))

    def test_external_skill_from_another_source_never_overwritten(self):
        ext_skill = self.home / ".claude" / "skills" / "wiki"
        ext_skill.mkdir(parents=True)
        (ext_skill / "SKILL.md").write_text("# Managed by another repo\n", encoding="utf-8")

        res = self.run_install("--tools", "notion-cli", "--agents", "claude")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual((ext_skill / "SKILL.md").read_text(encoding="utf-8"), "# Managed by another repo\n")
        self.assertIn("wiki", res.stdout + res.stderr)
        # CLI still installed and CLAUDE.md still wired
        self.assertTrue((self.home / ".local" / "bin" / "notion-cli").is_file())
        self.assertIn("agent-cli:begin notion-cli", (self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"))

    def test_missing_token_reports_terminal_command(self):
        make_temp_repo_with_fake_tool(self.repo, fake_version="1.0.0", fake_check_ok=False)
        res = self.run_install("--tools", "fake-cli", "--agents", "none")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("FAKE_TOKEN", combined)
        self.assertIn('export FAKE_TOKEN="<your-token>"', combined)

    def test_no_terminal_no_args_exits_10_then_updates_installed(self):
        # Nothing installed + no TTY + no args -> exit 10, install nothing
        r0 = self.run_install()
        self.assertEqual(r0.returncode, 10, r0.stdout + r0.stderr)
        self.assertFalse((self.home / ".local" / "bin" / "fake-cli").exists())
        self.assertFalse((self.home / ".local" / "bin" / "notion-cli").exists())
        self.assertIn("fake-cli", r0.stdout)
        self.assertIn("notion-cli", r0.stdout)

        # Install fake-cli 1.0.0, bump to 1.2.0, run no-args non-TTY -> updates fake-cli only!
        r1 = self.run_install("--tools", "fake-cli", "--agents", "none")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        make_temp_repo_with_fake_tool(self.repo, fake_version="1.2.0")

        r2 = self.run_install()
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        v = subprocess.run([str(self.home / ".local" / "bin" / "fake-cli"), "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(v.stdout.strip(), "fake-cli 1.2.0")
        self.assertFalse((self.home / ".local" / "bin" / "notion-cli").exists())

    def test_halfway_stop_leaves_existing_install_intact(self):
        r1 = self.run_install("--tools", "fake-cli", "--agents", "none")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)

        # Corrupt 2.0.0 with a syntax error so staging/compile fails halfway through
        make_temp_repo_with_fake_tool(self.repo, fake_version="2.0.0")
        (self.repo / "src" / "fake_cli" / "main.py").write_text("def broken(:\n", encoding="utf-8")

        r_fail = self.run_install("--update")
        self.assertNotEqual(r_fail.returncode, 0)

        # Live 1.0.0 launcher MUST still work cleanly
        v = subprocess.run([str(self.home / ".local" / "bin" / "fake-cli"), "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(v.stdout.strip(), "fake-cli 1.0.0")
        rec = json.loads((self.home / ".local" / "share" / "agent-cli" / "installed.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["tools"]["fake-cli"]["version"], "1.0.0")

        # Fix 2.0.0 and retry -> succeeds cleanly
        make_temp_repo_with_fake_tool(self.repo, fake_version="2.0.0")
        r_ok = self.run_install("--update")
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        v2 = subprocess.run([str(self.home / ".local" / "bin" / "fake-cli"), "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(v2.stdout.strip(), "fake-cli 2.0.0")

    def test_upgrade_existing_single_file_notion_cli_and_rollback(self):
        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        legacy = bin_dir / "notion-cli"
        legacy_body = "#!/usr/bin/env python3\nprint('legacy-single-file-v0')\n"
        legacy.write_text(legacy_body, encoding="utf-8")
        legacy.chmod(0o755)

        # Plan reports legacy single-file install
        plan = json.loads(self.run_install("--plan", "--json").stdout)
        nt = next(t for t in plan["tools"] if t["id"] == "notion-cli")
        self.assertTrue(nt["installed"])
        self.assertEqual(nt["installed_version"], "legacy")

        # Upgrade atomically
        up = self.run_install("--tools", "notion-cli", "--agents", "none")
        self.assertEqual(up.returncode, 0, up.stdout + up.stderr)
        h = subprocess.run([str(legacy), "--help"], capture_output=True, text=True, check=True)
        self.assertIn("notion-cli", h.stdout)

        # Rollback restores exact legacy single-file script
        rb = self.run_install("--rollback", "notion-cli")
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        self.assertEqual(legacy.read_text(encoding="utf-8"), legacy_body)
        out = subprocess.run([str(legacy)], capture_output=True, text=True, check=True)
        self.assertEqual(out.stdout.strip(), "legacy-single-file-v0")

    def test_legacy_flags_check_dest_skills_dir_copy_and_link(self):
        chk = self.run_install("--check")
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertIn("OK:", chk.stdout)

        dest_link = self.root / "link-bin"
        lnk = self.run_install("--dest", str(dest_link), "--link")
        self.assertEqual(lnk.returncode, 0, lnk.stdout + lnk.stderr)
        self.assertTrue((dest_link / "notion-cli").is_symlink())
        subprocess.run([str(dest_link / "notion-cli"), "--help"], capture_output=True, check=True)

        dest_copy = self.root / "copy-bin"
        sk_dir = self.root / "out-skills"
        cpy = self.run_install("--dest", str(dest_copy), "--copy", "--skills-dir", str(sk_dir))
        self.assertEqual(cpy.returncode, 0, cpy.stdout + cpy.stderr)
        self.assertTrue((dest_copy / "notion-cli").is_file())
        self.assertFalse((dest_copy / "notion-cli").is_symlink())
        self.assertTrue((sk_dir / "wiki" / "SKILL.md").is_file())

    def test_python39_stock_macos_compatibility(self):
        py39 = Path("/usr/bin/python3")
        if not py39.is_file():
            self.skipTest("/usr/bin/python3 not present")
        env = {"HOME": str(self.home), "PATH": "/usr/bin:/bin", "USER": "testuser"}
        r1 = subprocess.run(
            [str(self.repo / "install.sh"), "--plan", "--json"],
            cwd=str(self.repo),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertIn("notion-cli", json.loads(r1.stdout)["tools"][1]["id"])

    def test_single_tool_plan_offers_install_and_skip(self):
        # Run against real repo (which currently has 1 tool: notion-cli)
        res = self.run_install("--plan", "--json", repo=REPO_ROOT)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual([t["id"] for t in data["tools"]], ["notion-cli"])
        q1_ids = [o["id"] for o in data["questions"][0]["options"]]
        self.assertEqual(q1_ids, ["notion-cli", "skip"])

    def test_missing_token_on_notion_cli_prints_keychain_hint(self):
        res = self.run_install("--tools", "notion-cli", "--agents", "none")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        combined = res.stdout + res.stderr
        self.assertIn("token missing", combined.lower())
        self.assertIn("security add-generic-password", combined)

    def test_interactive_tty_menu_and_blank_cancel(self):
        import pty
        import select

        def run_with_pty(inputs: list[bytes]) -> tuple[int, str]:
            master_fd, slave_fd = pty.openpty()
            env = {
                "HOME": str(self.home),
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "USER": "testuser",
            }
            proc = subprocess.Popen(
                [str(self.repo / "install.sh")],
                cwd=str(self.repo),
                env=env,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)
            out_chunks: list[bytes] = []
            idx = 0
            try:
                while True:
                    rlist, _, _ = select.select([master_fd], [], [], 0.2)
                    if rlist:
                        try:
                            chunk = os.read(master_fd, 4096)
                            if not chunk:
                                break
                            out_chunks.append(chunk)
                            if idx < len(inputs) and b":" in chunk:
                                os.write(master_fd, inputs[idx])
                                idx += 1
                        except OSError:
                            break
                    elif proc.poll() is not None:
                        break
            finally:
                os.close(master_fd)
            rc = proc.wait(timeout=15)
            return rc, b"".join(out_chunks).decode("utf-8", errors="replace")

        # Blank input cancels and installs nothing
        rc_cancel, out_cancel = run_with_pty([b"\n"])
        self.assertEqual(rc_cancel, 0, out_cancel)
        self.assertIn("Which tools do you want to install?", out_cancel)
        self.assertFalse((self.home / ".local" / "bin" / "fake-cli").exists())

        # Select tool 1 (fake-cli) and agent "none" (last option)
        plan = json.loads(self.run_install("--plan", "--json").stdout)
        none_idx = len(plan["questions"][1]["options"])
        rc_ok, out_ok = run_with_pty([b"1\n", f"{none_idx}\n".encode("utf-8")])
        self.assertEqual(rc_ok, 0, out_ok)
        self.assertTrue((self.home / ".local" / "bin" / "fake-cli").is_file())
        self.assertFalse((self.home / ".local" / "bin" / "notion-cli").exists())

    def test_review_defects_regression(self):
        # 1. --skills-dir never overwrites external or locally modified skills
        sk_dir = self.root / "ext-skills"
        (sk_dir / "fake-skill").mkdir(parents=True)
        (sk_dir / "fake-skill" / "SKILL.md").write_text("# External skill\n", encoding="utf-8")
        r_sd = self.run_install("--tools", "fake-cli", "--agents", "none", "--skills-dir", str(sk_dir))
        self.assertEqual(r_sd.returncode, 0, r_sd.stdout + r_sd.stderr)
        self.assertEqual((sk_dir / "fake-skill" / "SKILL.md").read_text(encoding="utf-8"), "# External skill\n")

        # 2. --update --tools <uninstalled> refuses to install an uninstalled tool
        r_uninst = self.run_install("--update", "--tools", "notion-cli")
        self.assertNotEqual(r_uninst.returncode, 0)
        self.assertFalse((self.home / ".local" / "bin" / "notion-cli").exists())

        # 3. --update preserves --link mode
        r_lnk = self.run_install("--tools", "notion-cli", "--agents", "none", "--link")
        self.assertEqual(r_lnk.returncode, 0, r_lnk.stdout + r_lnk.stderr)
        self.assertTrue((self.home / ".local" / "bin" / "notion-cli").is_symlink())
        r_up = self.run_install("--update", "--tools", "notion-cli")
        self.assertEqual(r_up.returncode, 0, r_up.stdout + r_up.stderr)
        self.assertTrue((self.home / ".local" / "bin" / "notion-cli").is_symlink())

        # 4. Symlinked skill (broken and valid) never crashes install or remove
        broken_sk = self.home / ".claude" / "skills" / "fake-skill"
        broken_sk.symlink_to(self.root / "does-not-exist")
        r_sym = self.run_install("--tools", "fake-cli", "--agents", "claude")
        self.assertEqual(r_sym.returncode, 0, r_sym.stdout + r_sym.stderr)
        self.assertTrue(broken_sk.is_symlink())

        # 5. CRLF instructions file + symlinked instructions file + unrelated blank lines preserved + no redundant backup
        real_md = self.root / "dotfiles-AGENTS.md"
        real_md.write_bytes(b"# Header\r\n\r\n\r\nKeep triple newline above.\r\n")
        custom_agent = self.root / "dot-agent"
        custom_agent.mkdir()
        link_md = custom_agent / "AGENTS.md"
        link_md.symlink_to(real_md)

        r_c1 = self.run_install("--tools", "fake-cli", "--agents", f"custom:{custom_agent}")
        self.assertEqual(r_c1.returncode, 0, r_c1.stdout + r_c1.stderr)
        self.assertTrue(link_md.is_symlink(), "Symlinked instructions file must stay a symlink")
        baks_1 = list((self.home / ".local" / "share" / "agent-cli" / "backups").rglob("*.bak"))
        r_c2 = self.run_install("--tools", "fake-cli", "--agents", f"custom:{custom_agent}")
        self.assertEqual(r_c2.returncode, 0, r_c2.stdout + r_c2.stderr)
        baks_2 = list((self.home / ".local" / "share" / "agent-cli" / "backups").rglob("*.bak"))
        self.assertEqual(len(baks_1), len(baks_2), "Unchanged second run must not create extra backup")
        self.assertEqual(real_md.read_bytes().count(b"agent-cli:begin fake-cli"), 1)

        r_rm = self.run_install("--remove", "fake-cli")
        self.assertEqual(r_rm.returncode, 0, r_rm.stdout + r_rm.stderr)
        self.assertEqual(real_md.read_bytes(), b"# Header\r\n\r\n\r\nKeep triple newline above.\r\n")

        # 6. Legacy single-file install appears in --status --json
        (self.home / ".local" / "bin" / "fake-cli").write_text("#!/bin/sh\necho old\n", encoding="utf-8")
        (self.home / ".local" / "bin" / "fake-cli").chmod(0o755)
        st = json.loads(self.run_install("--status", "--json").stdout)
        self.assertEqual(st["tools"]["fake-cli"]["version"], "legacy")

        # 7. --check does not create __pycache__ in repo
        for pc in list(self.repo.rglob("__pycache__")):
            shutil.rmtree(pc)
        chk = self.run_install("--check")
        self.assertEqual(chk.returncode, 0, chk.stdout + chk.stderr)
        self.assertEqual(list(self.repo.rglob("__pycache__")), [])

    def test_codex_uses_agents_skills_and_codex_agents_md(self):
        plan = json.loads(self.run_install("--plan", "--json").stdout)
        codex = next(a for a in plan["agents"] if a["id"] == "codex")
        self.assertEqual(Path(codex["skills_dir"]), self.home / ".agents" / "skills")
        self.assertEqual(Path(codex["instructions_file"]), self.home / ".codex" / "AGENTS.md")

        res = self.run_install("--tools", "fake-cli", "--agents", "codex")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertTrue((self.home / ".agents" / "skills" / "fake-skill" / "SKILL.md").is_file())
        self.assertFalse((self.home / ".codex" / "skills" / "fake-skill").exists())
        codex_md = (self.home / ".codex" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("<!-- agent-cli:begin fake-cli -->", codex_md)

    def test_interrupted_first_upgrade_preserves_legacy_backup_and_rollback(self):
        import importlib.util
        from unittest import mock

        bin_dir = self.home / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        share_dir = self.home / ".local" / "share" / "agent-cli"
        legacy = bin_dir / "notion-cli"
        orig_bytes = b"#!/usr/bin/env python3\n# exact original legacy v0\nprint('legacy-exact-v0')\n"
        legacy.write_bytes(orig_bytes)
        legacy.chmod(0o755)

        spec = importlib.util.spec_from_file_location("agent_cli_installer_under_test", self.repo / "installer" / "install.py")
        inst = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(inst)

        # Simulate stopping after the launcher is replaced but before installed.json is written.
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            with mock.patch.object(inst, "save_installed_state", side_effect=RuntimeError("interrupted")):
                with self.assertRaises(RuntimeError):
                    inst.execute_install(
                        self.repo,
                        ["notion-cli"],
                        [],
                        bin_dir,
                        share_dir,
                        "copy",
                        run_checks=False,
                    )

        # Launcher was replaced, installed.json was NOT written, and legacy backup holds original bytes.
        self.assertNotEqual(legacy.read_bytes(), orig_bytes)
        self.assertFalse((share_dir / "installed.json").exists())
        legacy_backup = share_dir / "notion-cli" / "legacy-backup" / "notion-cli"
        self.assertTrue(legacy_backup.is_file())
        self.assertEqual(legacy_backup.read_bytes(), orig_bytes)

        # Second run completes install and must NOT overwrite the existing legacy backup.
        r2 = self.run_install("--tools", "notion-cli", "--agents", "none")
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertEqual(legacy_backup.read_bytes(), orig_bytes)

        # Rollback restores the original legacy binary byte for byte.
        rb = self.run_install("--rollback", "notion-cli")
        self.assertEqual(rb.returncode, 0, rb.stdout + rb.stderr)
        self.assertEqual(legacy.read_bytes(), orig_bytes)

        # Existing legacy backup must never be overwritten even if state is wiped and launcher changes.
        (share_dir / "installed.json").unlink()
        legacy.write_bytes(b"#!/usr/bin/env python3\nprint('other-file')\n")
        legacy.chmod(0o755)
        r3 = self.run_install("--tools", "notion-cli", "--agents", "none")
        self.assertEqual(r3.returncode, 0, r3.stdout + r3.stderr)
        self.assertEqual(legacy_backup.read_bytes(), orig_bytes)

    def test_check_fails_when_tool_files_change_without_manifest_update(self):
        notion_manifest = json.loads((REPO_ROOT / "tools" / "notion-cli" / "tool.json").read_text(encoding="utf-8"))
        self.assertEqual(notion_manifest["version"], "1.1.0")
        self.assertTrue(notion_manifest.get("files_sha256"), "tool.json must store files_sha256")

        # Mutate a tool file without updating tool.json -> --check must fail.
        main_py = self.repo / "src" / "fake_cli" / "main.py"
        main_py.write_text(main_py.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        chk = self.run_install("--check")
        self.assertNotEqual(chk.returncode, 0, "Expected --check to fail after tool files changed")

        # In a git repo with origin/main at 1.0.0, updating files_sha256 without bumping version must still fail.
        git_repo = self.root / "git-repo"
        git_repo.mkdir()
        make_temp_repo_with_fake_tool(git_repo, fake_version="1.0.0")
        git_env = {
            "HOME": str(self.home),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init", "-b", "main"], cwd=str(git_repo), env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "add", "."], cwd=str(git_repo), env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "initial"], cwd=str(git_repo), env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=str(git_repo), env=git_env, check=True, capture_output=True)
        subprocess.run(["git", "checkout", "-b", "feat/change"], cwd=str(git_repo), env=git_env, check=True, capture_output=True)

        # Modify fake-cli file and update files_sha256 WITHOUT bumping version -> must fail.
        g_main = git_repo / "src" / "fake_cli" / "main.py"
        g_main.write_text(g_main.read_text(encoding="utf-8") + "\n# new feature\n", encoding="utf-8")
        mf_path = git_repo / "tools" / "fake-cli" / "tool.json"
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
        fh = {
            rel: hashlib.sha256((git_repo / rel).read_bytes()).hexdigest()
            for rel in ("bin/fake-cli", "src/fake_cli/__init__.py", "src/fake_cli/main.py", "skills/fake-skill/SKILL.md")
        }
        dh = hashlib.sha256()
        for rel in sorted(fh):
            dh.update(f"{rel}\0{fh[rel]}\n".encode("utf-8"))
        mf["files_sha256"] = dh.hexdigest()
        mf_path.write_text(json.dumps(mf, indent=2) + "\n", encoding="utf-8")

        chk_same_ver = self.run_install("--check", repo=git_repo)
        self.assertNotEqual(chk_same_ver.returncode, 0, "Expected --check to fail when version did not bump since origin/main")

        # Bump version to 1.0.1 -> --check must pass.
        mf["version"] = "1.0.1"
        mf_path.write_text(json.dumps(mf, indent=2) + "\n", encoding="utf-8")
        chk_bumped = self.run_install("--check", repo=git_repo)
        self.assertEqual(chk_bumped.returncode, 0, chk_bumped.stdout + chk_bumped.stderr)

    def test_plan_shows_update_when_installed_files_differ_from_repo(self):
        r1 = self.run_install("--tools", "fake-cli", "--agents", "none")
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)

        plan1 = json.loads(self.run_install("--plan", "--json").stdout)
        f1 = next(t for t in plan1["tools"] if t["id"] == "fake-cli")
        self.assertTrue(f1["installed"])
        self.assertFalse(f1["update_available"])

        # Change repo file WITHOUT bumping version -> --plan must report an update.
        main_py = self.repo / "src" / "fake_cli" / "main.py"
        main_py.write_text(main_py.read_text(encoding="utf-8") + "\n# drift\n", encoding="utf-8")

        plan2 = json.loads(self.run_install("--plan", "--json").stdout)
        f2 = next(t for t in plan2["tools"] if t["id"] == "fake-cli")
        self.assertTrue(f2["update_available"], "Expected --plan --json to flag update_available when files differ")

        plan2_txt = self.run_install("--plan").stdout
        self.assertIn("update", plan2_txt.lower())

        # Updating reconciles installed files so update_available returns to False.
        up = self.run_install("--update")
        self.assertEqual(up.returncode, 0, up.stdout + up.stderr)
        plan3 = json.loads(self.run_install("--plan", "--json").stdout)
        f3 = next(t for t in plan3["tools"] if t["id"] == "fake-cli")
        self.assertFalse(f3["update_available"])

    def _installed_state(self) -> dict:
        path = self.home / ".local" / "share" / "agent-cli" / "installed.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def _fake_update_available(self) -> bool:
        plan = json.loads(self.run_install("--plan", "--json").stdout)
        return next(t for t in plan["tools"] if t["id"] == "fake-cli")["update_available"]

    def test_skill_change_fails_check_and_shows_update(self):
        self.assertEqual(self.run_install("--tools", "fake-cli", "--agents", "claude").returncode, 0)
        self.assertFalse(self._fake_update_available())

        repo_skill = self.repo / "skills" / "fake-skill" / "SKILL.md"
        repo_skill.write_text(repo_skill.read_text(encoding="utf-8") + "\nNew rule.\n", encoding="utf-8")
        chk = self.run_install("--check")
        self.assertNotEqual(chk.returncode, 0, "--check must fail when a bundled skill changed")
        self.assertIn("fake-cli", chk.stderr)
        self.assertTrue(self._fake_update_available(), "--plan must show an update when a bundled skill changed")

        self.assertEqual(self.run_install("--update").returncode, 0)
        self.assertFalse(self._fake_update_available())

        # A skill that the user edited is never updated, so it must not show an update for ever.
        mine = self.home / ".claude" / "skills" / "fake-skill" / "SKILL.md"
        mine.write_text("# My edit\n", encoding="utf-8")
        repo_skill.write_text(repo_skill.read_text(encoding="utf-8") + "\nAnother rule.\n", encoding="utf-8")
        self.assertFalse(self._fake_update_available())

    def _wire_codex_with_old_folder(self) -> Path:
        agents = self.repo / "installer" / "agents.json"
        current = agents.read_text(encoding="utf-8")
        agents.write_text(current.replace("~/.agents/skills", "~/.codex/skills"), encoding="utf-8")
        self.assertEqual(self.run_install("--tools", "fake-cli", "--agents", "codex").returncode, 0)
        agents.write_text(current, encoding="utf-8")
        old = self.home / ".codex" / "skills" / "fake-skill"
        self.assertTrue((old / "SKILL.md").is_file())
        return old

    def test_moved_skills_folder_leaves_no_old_copy(self):
        old = self._wire_codex_with_old_folder()
        self.assertEqual(self.run_install("--update").returncode, 0)
        new = self.home / ".agents" / "skills" / "fake-skill"
        self.assertTrue((new / "SKILL.md").is_file())
        self.assertFalse(old.exists(), "The unchanged copy in the old folder must go")
        self.assertEqual(self.run_install("--remove", "fake-cli").returncode, 0)
        self.assertFalse(new.exists())

    def test_moved_skills_folder_keeps_an_edited_or_external_skill(self):
        old = self._wire_codex_with_old_folder()
        (old / "SKILL.md").write_text("# My edit\n", encoding="utf-8")
        new = self.home / ".agents" / "skills" / "fake-skill"
        new.mkdir(parents=True)
        # Same text as the recorded copy, but this installer did not put it here.
        shutil.copy2(self.repo / "skills" / "fake-skill" / "SKILL.md", new / "SKILL.md")
        up = self.run_install("--update")
        self.assertEqual(up.returncode, 0, up.stdout + up.stderr)
        self.assertEqual((old / "SKILL.md").read_text(encoding="utf-8"), "# My edit\n")
        self.assertIn("Kept", up.stdout)
        self.assertIn("not managed by agent-cli", up.stdout)
        self.assertEqual(self.run_install("--remove", "fake-cli").returncode, 0)
        self.assertTrue((new / "SKILL.md").is_file(), "An external skill must survive --remove")

    def test_skills_dir_copy_is_adopted_by_an_agent_with_the_same_folder(self):
        shared = self.home / ".agents" / "skills"
        self.assertEqual(
            self.run_install("--tools", "fake-cli", "--agents", "none", "--skills-dir", str(shared)).returncode, 0
        )
        res = self.run_install("--tools", "fake-cli", "--agents", "codex")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("Skipped skill", res.stdout)
        agents = self._installed_state()["agents"]
        self.assertIn("fake-skill", agents["codex"]["skills"])
        self.assertEqual([a for a in agents if a.startswith("skills-dir:")], [])

    def test_second_legacy_file_gets_its_own_backup(self):
        launcher = self.home / ".local" / "bin" / "fake-cli"
        launcher.parent.mkdir(parents=True)
        first, second = b"#!/bin/sh\necho first\n", b"#!/bin/sh\necho second\n"
        launcher.write_bytes(first)
        launcher.chmod(0o755)
        self.assertEqual(self.run_install("--tools", "fake-cli", "--agents", "none").returncode, 0)
        share = self.home / ".local" / "share" / "agent-cli"
        (share / "installed.json").unlink()
        launcher.write_bytes(second)
        self.assertEqual(self.run_install("--tools", "fake-cli", "--agents", "none").returncode, 0)
        self.assertEqual((share / "fake-cli" / "legacy-backup" / "fake-cli").read_bytes(), first)
        # Install again: the record must keep the newest original.
        self.assertEqual(self.run_install("--tools", "fake-cli", "--agents", "none").returncode, 0)
        self.assertEqual(self.run_install("--rollback", "fake-cli").returncode, 0)
        self.assertEqual(launcher.read_bytes(), second)

    def test_bundled_skill_has_no_link_that_breaks_after_install(self):
        import re

        for md in (REPO_ROOT / "skills").rglob("*.md"):
            skill_root = REPO_ROOT / "skills" / md.relative_to(REPO_ROOT / "skills").parts[0]
            for target in re.findall(r"\]\(([^)]+)\)", md.read_text(encoding="utf-8")):
                if "://" in target or target.startswith("#"):
                    continue
                full = (md.parent / target.split("#")[0]).resolve()
                self.assertTrue(full.exists() and skill_root in full.parents, f"{md}: {target} leaves the skill folder")


if __name__ == "__main__":
    unittest.main()
