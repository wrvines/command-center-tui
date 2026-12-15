import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import cc
import cc_cheatsheet
import cc_profiles


class CheatsheetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-cheatsheet-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.config_dir = self.base / "config"
        self.config_dir.mkdir(parents=True, exist_ok=True)

    def test_builtin_template_loads_and_covers_tabs_and_popup(self):
        entries = cc_cheatsheet.load_entries(config_dir=self.config_dir)
        self.assertGreaterEqual(len(entries), 20)
        keys = [e["key"] for e in entries]
        self.assertTrue(any("Ctrl+g, 1..5" in k for k in keys))
        self.assertTrue(any("Ctrl+g, Tab" in k for k in keys))
        self.assertTrue(any("Ctrl+g, ?" in k for k in keys))
        self.assertTrue(any("Ctrl+g, d" in k for k in keys))
        # Allowlisted built-in run commands are preserved
        apps_entry = next(e for e in entries if e["key"] == "Ctrl+g, a")
        self.assertEqual(apps_entry.get("run"), ["apps", "--inline"])

    def test_user_template_merges_sanitizes_and_disallows_run_injection(self):
        custom_path = self.config_dir / "cheatsheet.json"
        custom_path.write_text(json.dumps({
            "version": 1,
            "entries": [
                {
                    "category": "My\x1b[31mShortcuts",
                    "key": "my-cmd\x1b]2;evil\x07",
                    "summary": "Run custom\nworkflow",
                    "details": "Safe details",
                    "run": ["apps", "--inline"],
                }
            ],
        }), encoding="utf-8")
        entries = cc_cheatsheet.load_entries(config_dir=self.config_dir)
        first = entries[0]
        self.assertEqual(first["category"], "MyShortcuts")
        self.assertEqual(first["key"], "my-cmd")
        self.assertEqual(first["summary"], "Run custom workflow")
        # User entries cannot inject executable run arrays
        self.assertNotIn("run", first)

    def test_symlinked_user_template_is_refused(self):
        outside = self.base / "outside.json"
        outside.write_text('{"version": 1, "entries": []}', encoding="utf-8")
        link = self.config_dir / "cheatsheet.json"
        link.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            cc_cheatsheet.load_entries(config_dir=self.config_dir)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            cc_cheatsheet.init_user_template(config_dir=self.config_dir)

    def test_init_user_template_is_idempotent_and_private(self):
        target, created = cc_cheatsheet.init_user_template(config_dir=self.config_dir)
        self.assertTrue(created)
        self.assertTrue(target.is_file())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        original = target.read_text(encoding="utf-8")
        # Edit file and confirm second call never overwrites it
        target.write_text(original.replace("Custom", "MyOwn"), encoding="utf-8")
        target2, created2 = cc_cheatsheet.init_user_template(config_dir=self.config_dir)
        self.assertEqual(target2, target)
        self.assertFalse(created2)
        self.assertIn("MyOwn", target.read_text(encoding="utf-8"))

    def test_plain_formatting_and_query_filtering(self):
        entries = cc_cheatsheet.load_entries(config_dir=self.config_dir)
        rendered = cc_cheatsheet.format_plain(entries, query="tab", use_color=False)
        self.assertIn("Command Center Cheatsheet", rendered)
        self.assertIn("Ctrl+g, Tab", rendered)
        self.assertNotIn("ccenter doctor", rendered)
        empty = cc_cheatsheet.format_plain(entries, query="nonexistent-xyz-999", use_color=False)
        self.assertIn("No cheatsheet entries match", empty)

    def test_zellij_config_binds_cheatsheet_popup_and_tab_cycling(self):
        text = cc.zellij_config_content("linux")
        self.assertIn('bind "?" "/"', text)
        self.assertIn('"cheatsheet" "--inline"', text)
        self.assertIn('width "90%"', text)
        self.assertIn('height "88%"', text)
        self.assertIn('bind "Tab" "Right" { GoToNextTab; SwitchToMode "Locked"; }', text)
        self.assertIn('bind "Left" { GoToPreviousTab; SwitchToMode "Locked"; }', text)

    def test_profile_normalization_omits_transient_cheatsheet_popup(self):
        layout = """layout {
    tab name="DEV" focus=true {
        pane command="/opt/cc/bin/cc-shell"
        floating_panes {
            pane command="/opt/cc/bin/command-center" {
                args "cheatsheet" "--inline"
            }
        }
    }
}
"""
        normalized, panes = cc_profiles.normalize_layout(layout)
        self.assertNotIn("cheatsheet", normalized)
        self.assertEqual(len(panes), 1)
        self.assertEqual(panes[0]["mode"], "shell")

    def test_cli_keys_plain_and_init_template_work_without_tty(self):
        env = dict(os.environ, COMMAND_CENTER_HOME=str(self.base))
        env.pop("ZELLIJ", None)
        res = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/command-center"), "keys", "--plain", "--query", "tab"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertIn("Ctrl+g, Tab", res.stdout)
        self.assertIn("DEV -> SYSTEM -> AGENTS", res.stdout)

        init_res = subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/command-center"), "cheatsheet", "--init-template"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertIn("Created personal cheatsheet template", init_res.stdout)
        self.assertTrue((self.base / "config/cheatsheet.json").is_file())

    def test_cli_cheatsheet_inside_zellij_opens_floating_popup(self):
        fake_bin = self.base / "fake-bin"
        fake_bin.mkdir()
        record = self.base / "zellij-call.txt"
        fake_zellij = fake_bin / "zellij"
        fake_zellij.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {record}\n",
            encoding="utf-8",
        )
        fake_zellij.chmod(0o755)
        env = dict(
            os.environ,
            COMMAND_CENTER_HOME=str(self.base),
            ZELLIJ="0",
            ZELLIJ_SESSION_NAME="command-center",
            PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
        )
        subprocess.run(
            [sys.executable, "-B", str(ROOT / "bin/command-center"), "keys", "--query", "tab"],
            env=env, capture_output=True, text=True, check=True,
        )
        args = record.read_text(encoding="utf-8").splitlines()
        self.assertIn("new-pane", args)
        self.assertIn("--floating", args)
        self.assertIn("--close-on-exit", args)
        self.assertIn("--width", args)
        self.assertIn("90%", args)
        self.assertIn("--height", args)
        self.assertIn("88%", args)
        self.assertIn("cheatsheet", args)
        self.assertIn("--inline", args)
        self.assertIn("--query", args)
        self.assertIn("tab", args)

    def test_fzf_columns_align_to_popup_width(self):
        import cc_catalogs
        rows = [
            {"name": "Pi", "description": "Configured app · /home/will/.npm-global/bin/pi", "category": "AI Agents"},
            {"name": "Visual App Store (Textual)", "description": "Tabbed visual store with favorites", "category": "App Store"},
        ]
        formatted = cc_catalogs._format_fzf_lines(rows, columns=140).splitlines()
        self.assertEqual(len(formatted), 2)
        f0 = formatted[0].split("\t")
        f1 = formatted[1].split("\t")
        # Both rows align to the same column widths across the full box width
        self.assertEqual(len(f0[1]), len(f1[1]))
        self.assertEqual(len(f0[2]), len(f1[2]))
        self.assertGreater(len(f0[2]), 60)


if __name__ == "__main__":
    unittest.main()
