"""Smart workspace profiles: KDL normalization, auto-start classification, backups, and session boot."""
import json
import os
import pty
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import cc_hosts as hosts
import cc_profiles as profiles


SAMPLE_DUMP = f'''layout {{
    cwd "/srv/ai"
    tab name="MAIN" focus=true {{
        pane size=1 borderless=true {{
            plugin location="zellij:tab-bar"
        }}
        pane split_direction="vertical" {{
            pane command="/usr/bin/env" cwd="/srv/ai/project {{1}}" size="50%" {{
                args "PATH=/usr/bin" "CC_ROOT={ROOT}" "{ROOT / 'bin/cc-panel'}" "btop" "--compact"
            }}
            pane split_direction="horizontal" {{
                pane command="/usr/bin/env" cwd="/srv/ai" {{
                    args "PATH=/usr/bin" "{ROOT / 'bin/cc-remote'}" "llm" "nvtop"
                }}
                pane command="{ROOT / 'bin/cc-panel'}" cwd="/srv/ai" {{
                    args "opencode"
                }}
                pane command="{ROOT / 'bin/cc-shell'}" cwd="/srv/ai/manual-agent"
                pane command="{ROOT / 'bin/cc-shell'}" cwd="/srv/ai/manual-mon"
                pane command="{ROOT / 'bin/cc-shell'}" cwd="/srv/ai/scratch"
            }}
        }}
        floating_panes {{
            pane command="{ROOT / 'bin/command-center'}" {{
                args "apps" "--inline"
            }}
        }}
        pane size=2 borderless=true {{
            plugin location="zellij:status-bar"
        }}
    }}
    tab name="REMOTE" {{
        pane command="{ROOT / 'bin/cc-remote'}" cwd="/srv/ai" {{
            args "llm"
        }}
        pane command="{ROOT / 'bin/cc-panel'}" cwd="/srv/ai" start_suspended=true {{
            args "apps"
        }}
    }}
}}
'''


class ProfileNormalizationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-prof-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.host_reg = hosts.HostRegistry(config_dir=self.base / "config", home=self.base / "home")
        self.host_reg.add_host("llm", "llm-server", name="LLM Inference", role="llm", tools=["nvtop", "btop"])
        self.prof_reg = profiles.ProfileRegistry(config_dir=self.base / "config", data_dir=self.base / "data")

    def test_smart_classification_env_unwrap_shell_recognition_and_menu_omission(self):
        live_panes = [
            {"tab_position": 0, "is_plugin": False, "pane_cwd": "/srv/ai/manual-agent", "terminal_command": "opencode"},
            {"tab_position": 0, "is_plugin": False, "pane_cwd": "/srv/ai/manual-mon", "terminal_command": "btop"},
            {"tab_position": 0, "is_plugin": False, "pane_cwd": "/srv/ai/scratch", "terminal_command": "git status"},
        ]
        normalized, summary = profiles.normalize_layout(
            SAMPLE_DUMP, live_panes=live_panes, host_registry=self.host_reg
        )
        # Transient floating menu pane and empty floating_panes block must be omitted
        self.assertNotIn('args "apps" "--inline"', normalized)
        self.assertNotIn("floating_panes", normalized)
        # Plugin panes and braced cwd paths preserved
        self.assertIn('plugin location="zellij:tab-bar"', normalized)
        self.assertIn('cwd="/srv/ai/project {1}"', normalized)
        # /usr/bin/env unwrapped
        self.assertNotIn('command="/usr/bin/env"', normalized)

        modes = [(p["tab"], p["label"], p["mode"]) for p in summary]
        self.assertEqual(modes, [
            ("MAIN", "btop (compact)", "auto_start"),
            ("MAIN", "llm: nvtop (GPU monitor)", "auto_start"),
            ("MAIN", "opencode", "suspended"),
            ("MAIN", "opencode", "suspended"),
            ("MAIN", "btop", "auto_start"),
            ("MAIN", "shell", "shell"),
            ("REMOTE", "llm: shell", "suspended"),
            ("REMOTE", "app picker", "suspended"),
        ])

        # Verify actual KDL start_suspended placement
        inspected = profiles.inspect_layout_panes(normalized, host_registry=self.host_reg)
        self.assertEqual([(p["label"], p["mode"]) for p in inspected], [(p["label"], p["mode"]) for p in summary])

    def test_reviewer_can_override_pane_modes_before_rendering(self):
        def flip_opencode(panes):
            updated = []
            for p in panes:
                item = dict(p)
                if item["label"] == "opencode":
                    item["mode"] = "auto_start"
                updated.append(item)
            return updated

        normalized, summary = profiles.normalize_layout(
            SAMPLE_DUMP, host_registry=self.host_reg, reviewer=flip_opencode
        )
        inspected = profiles.inspect_layout_panes(normalized, host_registry=self.host_reg)
        opencode_modes = [p["mode"] for p in inspected if p["label"] == "opencode"]
        self.assertEqual(opencode_modes, ["auto_start"])

    def test_save_update_backup_default_delete_and_safety_checks(self):
        first = self.prof_reg.save("mac-mini", SAMPLE_DUMP, theme="oh-my-pi", make_default=True,
                                   host_registry=self.host_reg)
        self.assertEqual(first["theme"], "oh-my-pi")
        self.assertTrue(first["is_default"])
        self.assertIsNone(first["backup"])
        self.assertEqual(stat.S_IMODE(self.prof_reg.file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(Path(first["path"]).stat().st_mode), 0o600)
        original_bytes = Path(first["path"]).read_bytes()

        # Refuses overwrite without update=True
        with self.assertRaisesRegex(ValueError, "--update"):
            self.prof_reg.save("mac-mini", SAMPLE_DUMP, update=False)
        self.assertEqual(Path(first["path"]).read_bytes(), original_bytes)

        # Updating writes timestamped backup first
        updated = self.prof_reg.save("mac-mini", 'layout { tab name="ONE" { pane; } }\n',
                                     theme="command-center", update=True)
        self.assertIsNotNone(updated["backup"])
        self.assertEqual(Path(updated["backup"]).read_bytes(), original_bytes)
        self.assertEqual(stat.S_IMODE(Path(updated["backup"]).stat().st_mode), 0o600)
        self.assertEqual(len(self.prof_reg.backups("mac-mini")), 1)

        # Delete writes another backup and clears default
        del_backup = self.prof_reg.delete("mac-mini")
        self.assertIsNotNone(del_backup)
        self.assertIsNone(self.prof_reg.default_profile())
        self.assertEqual(self.prof_reg.profiles(), [])

        # Symlink refusal & corrupt JSON preservation
        self.prof_reg.file.unlink()
        elsewhere = self.base / "elsewhere.json"
        elsewhere.write_text('{"schema": 1, "default": null, "profiles": {}}')
        self.prof_reg.file.symlink_to(elsewhere)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            self.prof_reg.settings()
        self.prof_reg.file.unlink()
        self.prof_reg.file.write_text("{corrupt")
        with self.assertRaisesRegex(ValueError, "profiles.json"):
            self.prof_reg.save("laptop", 'layout { tab name="T" { pane; } }\n')
        self.assertEqual(self.prof_reg.file.read_text(), "{corrupt")

    def test_swap_layouts_are_skipped_by_pane_scanner_and_injected_for_saved_profiles(self):
        with_swaps = profiles.ensure_swap_layouts(SAMPLE_DUMP)
        self.assertIn('swap_tiled_layout name="vertical-stack"', with_swaps)
        self.assertIn('swap_tiled_layout name="side-by-side"', with_swaps)
        self.assertEqual(profiles.ensure_swap_layouts(with_swaps), with_swaps)
        normalized, summary = profiles.normalize_layout(with_swaps, host_registry=self.host_reg)
        self.assertIn('swap_tiled_layout name="vertical-stack"', normalized)
        self.assertEqual(len(summary), 8)


class ProfileSessionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-prof-cli-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.tools = self.base / "tools"
        self.tools.mkdir()
        self.log = self.base / "zellij.jsonl"
        self.dump_file = self.base / "dump.kdl"
        self.dump_file.write_text(SAMPLE_DUMP)
        fake_zellij = self.tools / "zellij"
        fake_zellij.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CC_TEST_LOG'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if 'list-sessions' in sys.argv:\n"
            "    print(os.environ.get('CC_TEST_SESSIONS', ''))\n"
            "elif 'dump-layout' in sys.argv:\n"
            "    print(open(os.environ['CC_TEST_DUMP']).read())\n"
            "elif 'list-panes' in sys.argv:\n"
            "    print(os.environ.get('CC_TEST_PANES', '[]'))\n"
        )
        fake_zellij.chmod(0o755)
        self.env = dict(
            os.environ,
            COMMAND_CENTER_HOME=str(self.base / "state"),
            CC_TEST_LOG=str(self.log),
            CC_TEST_DUMP=str(self.dump_file),
            PATH=str(self.tools) + os.pathsep + os.environ["PATH"],
        )
        self.env.pop("ZELLIJ", None)
        self.env.pop("TMUX", None)

    def launch(self, *args, env_extra=None):
        env = dict(self.env, **(env_extra or {}))
        master, slave = pty.openpty()
        try:
            return subprocess.run(
                [str(ROOT / "bin/command-center"), *args],
                env=env, stdin=slave, stdout=slave, stderr=subprocess.PIPE, text=True, timeout=10,
            )
        finally:
            os.close(slave)
            os.close(master)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_profile_save_default_reboot_vs_live_reattach_and_dedicated_profile_session(self):
        launcher = str(ROOT / "bin/command-center")
        # Register llm host so nvtop is classified as auto_start
        subprocess.run([launcher, "hosts", "add", "llm", "llm-box", "--tools", "nvtop"],
                       env=self.env, check=True, capture_output=True, text=True)

        # Save default profile `mac-mini` from inside an oh-my-pi Zellij session
        save = subprocess.run(
            [launcher, "profile", "save", "mac-mini", "--default"],
            env=dict(self.env, ZELLIJ="1", CC_THEME="oh-my-pi"),
            capture_output=True, text=True,
        )
        self.assertEqual(save.returncode, 0, save.stderr)
        self.assertIn("theme=oh-my-pi", save.stdout)
        self.assertIn("Default profile: mac-mini", save.stdout)

        # Save a second profile `laptop` with default baseline theme
        save2 = subprocess.run(
            [launcher, "profile", "save", "laptop"],
            env=dict(self.env, ZELLIJ="1", CC_THEME="command-center"),
            capture_output=True, text=True,
        )
        self.assertEqual(save2.returncode, 0, save2.stderr)

        # 1) Fresh `ccenter` boots shared `command-center` session using default profile + saved oh-my-pi theme
        self.log.unlink()
        fresh = self.launch()
        self.assertEqual(fresh.returncode, 0, fresh.stderr)
        last = self.calls()[-1]
        self.assertIn("platform-oh-my-pi.kdl", last[last.index("--config") + 1])
        self.assertEqual(last[-3:], ["attach", "--create", "command-center"])
        self.assertIn("--layout-string", last)
        self.assertIn('args "llm" "nvtop"', last[last.index("--layout-string") + 1])

        # 2) LIVE `command-center` session always reattaches without layout or delete-session
        self.log.unlink()
        live = self.launch(env_extra={"CC_TEST_SESSIONS": "command-center [Created 5m ago]\n"})
        self.assertEqual(live.returncode, 0, live.stderr)
        self.assertEqual(self.calls()[-1][-2:], ["attach", "command-center"])
        self.assertFalse(any("delete-session" in c for c in self.calls()))

        # 3) EXITED `command-center` session after reboot clears stale snapshot and boots fresh from profile
        self.log.unlink()
        exited = self.launch(env_extra={"CC_TEST_SESSIONS": "command-center [Created 2h ago] (EXITED - attach to resurrect)\n"})
        self.assertEqual(exited.returncode, 0, exited.stderr)
        calls = self.calls()
        self.assertTrue(any("delete-session" in c and c[-1] == "command-center" for c in calls))
        self.assertEqual(calls[-1][-3:], ["attach", "--create", "command-center"])
        self.assertIn("--layout-string", calls[-1])

        # 4) `--profile laptop` launches dedicated `cc-laptop` session with baseline theme
        self.log.unlink()
        lap = self.launch("--profile", "laptop")
        self.assertEqual(lap.returncode, 0, lap.stderr)
        last = self.calls()[-1]
        self.assertIn("platform.kdl", last[last.index("--config") + 1])
        self.assertEqual(last[-3:], ["attach", "--create", "cc-laptop"])

        # 5) `reset` still boots built-in starter layout in `fresh-start` (not hijacked by default profile)
        self.log.unlink()
        rst = self.launch("reset")
        self.assertEqual(rst.returncode, 0, rst.stderr)
        last = self.calls()[-1]
        self.assertEqual(last[-3:], ["attach", "--create", "fresh-start"])
        self.assertIn('tab name="DEV"', last[last.index("--layout-string") + 1])

        # 6) Clearing default profile restores native Zellij resurrection for EXITED sessions
        subprocess.run([launcher, "profile", "default", "--clear"], env=self.env, check=True, capture_output=True)
        self.log.unlink()
        resurrect = self.launch(env_extra={"CC_TEST_SESSIONS": "command-center [Created 2h ago] (EXITED - attach to resurrect)\n"})
        self.assertEqual(resurrect.returncode, 0, resurrect.stderr)
        self.assertFalse(any("delete-session" in c for c in self.calls()))
        self.assertEqual(self.calls()[-1][-2:], ["attach", "command-center"])


if __name__ == "__main__":
    unittest.main()
