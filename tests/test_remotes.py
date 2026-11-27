"""Remote host registry, resilient SSH wrapper, headless URL links, and server installer mode."""
import importlib.util
import io
import json
import os
import pty
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import cc_catalogs as catalogs
import cc_hosts as hosts

spec = importlib.util.spec_from_file_location("setup_server_check", ROOT / "scripts/setup.py")
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class RemoteHostRegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-hosts-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.registry = hosts.HostRegistry(
            config_dir=self.base / "config",
            home=self.base / "home",
            environ={"PATH": os.environ["PATH"]},
        )

    def test_add_list_update_and_remove_hosts_and_tools(self):
        self.registry.add_host(
            "LLM", "llm-server", name="LLM Inference", role="llm",
            description="Two hosted LLM engines", tools=["nvtop", "btop"]
        )
        listed = self.registry.hosts()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["id"], "llm")
        self.assertEqual(listed[0]["target"], "llm-server")
        self.assertTrue(listed[0]["tools"]["nvtop"]["auto_start"])
        self.assertTrue(listed[0]["tools"]["btop"]["auto_start"])
        self.assertEqual(stat.S_IMODE(self.registry.file.stat().st_mode), 0o600)

        self.registry.add_tool("llm", "vllm-logs", argv=["journalctl", "-u", "vllm", "-f"],
                               name="vLLM logs", auto_start=True)
        record, tool = self.registry.resolve_remote("llm", "vllm-logs")
        self.assertEqual(record["target"], "llm-server")
        self.assertEqual(tool["argv"], ["journalctl", "-u", "vllm", "-f"])
        self.assertTrue(tool["auto_start"])

        # Duplicate host or tool requires --replace
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.registry.add_host("llm", "other-target")
        with self.assertRaisesRegex(ValueError, "already saved"):
            self.registry.add_tool("llm", "nvtop", argv=["nvtop", "-p"])

        self.registry.add_tool("llm", "nvtop", argv=["nvtop", "-p"], replace=True)
        _, updated = self.registry.resolve_remote("llm", "nvtop")
        self.assertEqual(updated["argv"], ["nvtop", "-p"])

        self.registry.remove_tool("llm", "vllm-logs")
        self.assertNotIn("vllm-logs", self.registry.get("llm")["tools"])

        self.registry.remove_host("llm")
        self.assertEqual(self.registry.hosts(), [])

    def test_rejects_option_targets_shell_syntax_and_symlinked_registry(self):
        for bad_target in ("-oProxyCommand=bad", "host with space", "host;rm -rf /", "host\nnext"):
            with self.subTest(bad_target=bad_target):
                with self.assertRaises(ValueError):
                    self.registry.add_host("srv", bad_target)

        self.registry.file.parent.mkdir(parents=True, exist_ok=True)
        elsewhere = self.base / "elsewhere.json"
        elsewhere.write_text('{"schema": 1, "hosts": {}}')
        self.registry.file.symlink_to(elsewhere)
        with self.assertRaisesRegex(ValueError, "symlinked"):
            self.registry.settings()

    def test_corrupt_hosts_file_is_never_overwritten(self):
        self.registry.file.parent.mkdir(parents=True, exist_ok=True)
        self.registry.file.write_text("{corrupt")
        with self.assertRaisesRegex(ValueError, "hosts.json"):
            self.registry.add_host("media", "media-box")
        self.assertEqual(self.registry.file.read_text(), "{corrupt")

    def test_ssh_config_discovery_skips_wildcards_and_comments(self):
        ssh_dir = self.base / "home/.ssh"
        ssh_dir.mkdir(parents=True)
        (ssh_dir / "config").write_text(
            "# Homelab servers\n"
            "Host *\n"
            "    ServerAliveInterval 60\n"
            "Host llm-server media-server # inline comment\n"
            "    User admin\n"
            "Host game-* !blocked-host games-box\n"
            "    HostName 100.64.0.20\n"
            "Host llm-server\n"
        )
        self.assertEqual(self.registry.ssh_config_aliases(), ["llm-server", "media-server", "games-box"])

    def test_ssh_command_uses_end_of_options_and_quotes_remote_argv(self):
        record = dict(id="llm", name="LLM", target="user@100.64.0.10", port=2222)
        tool = dict(id="logs", name="Logs", argv=["tail", "-F", "/var/log/my app.log"])
        cmd = hosts.ssh_command(record, tool, extra_args=["$(touch bad)"], ssh_bin="/usr/bin/ssh")
        self.assertEqual(cmd[:2], ["/usr/bin/ssh", "-t"])
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("-p") + 1], "2222")
        self.assertEqual(cmd[cmd.index("--") + 1], "user@100.64.0.10")
        self.assertEqual(cmd[-1], "tail -F '/var/log/my app.log' '$(touch bad)'")

        shell_cmd = hosts.ssh_command(record, None, ssh_bin="/usr/bin/ssh")
        self.assertNotIn("-t", shell_cmd)
        self.assertEqual(shell_cmd[-2:], ["--", "user@100.64.0.10"])

        with self.assertRaisesRegex(ValueError, "tool name"):
            hosts.ssh_command(record, None, extra_args=["ls"])


class RemoteWrapperAndCLITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-remote-cli-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.tools = self.base / "tools"
        self.tools.mkdir()
        self.log = self.base / "log.jsonl"
        fake_ssh = self.tools / "ssh"
        fake_ssh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CC_TEST_LOG'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "sys.exit(int(os.environ.get('CC_SSH_EXIT', '0')))\n"
        )
        fake_ssh.chmod(0o755)
        fake_zellij = self.tools / "zellij"
        fake_zellij.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CC_TEST_LOG'], 'a') as f:\n"
            "    f.write(json.dumps(['ZELLIJ', *sys.argv[1:]]) + '\\n')\n"
            "if 'list-panes' in sys.argv:\n"
            "    print(os.environ.get('CC_TEST_PANES', '[]'))\n"
            "elif '--return-selection' in sys.argv and os.environ.get('CC_TEST_ORIGIN'):\n"
            "    path = sys.argv[sys.argv.index('--return-selection') + 1]\n"
            "    with open(path, 'x') as f:\n"
            "        f.write(os.environ['CC_TEST_ORIGIN'])\n"
        )
        fake_zellij.chmod(0o755)
        self.env = dict(
            os.environ,
            COMMAND_CENTER_HOME=str(self.base / "state"),
            CC_TEST_LOG=str(self.log),
            PATH=str(self.tools) + os.pathsep + os.environ["PATH"],
        )
        self.env.pop("ZELLIJ", None)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_cli_hosts_add_list_and_remote_current_and_tiled_launch(self):
        launcher = str(ROOT / "bin/command-center")
        added = subprocess.run(
            [launcher, "hosts", "add", "llm", "llm-box", "--name", "LLM Box", "--role", "llm", "--tools", "nvtop,btop"],
            env=self.env, capture_output=True, text=True
        )
        self.assertEqual(added.returncode, 0, added.stderr)
        listed = subprocess.run([launcher, "hosts", "--list"], env=self.env, capture_output=True, text=True)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("llm\tLLM Box\tllm-box\tllm\tbtop,nvtop", listed.stdout)

        # Direct current-terminal launch runs ssh via cc-remote
        direct = subprocess.run([launcher, "remote", "llm", "nvtop"], env=self.env, capture_output=True, text=True)
        self.assertEqual(direct.returncode, 0, direct.stderr)
        ssh_args = self.calls()[-1]
        self.assertEqual(ssh_args[0], "-t")
        self.assertEqual(ssh_args[-2:], ["llm-box", "nvtop"])

        # Tiled and in-place launches inside Zellij use new-pane with cc-remote
        zenv = dict(self.env, ZELLIJ="1", CC_TEST_PANES=json.dumps([{"id": 4, "is_plugin": False}]))
        tiled = subprocess.run([launcher, "remote", "llm", "btop", "--direction", "right", "--", "--utf-force"],
                               env=zenv, capture_output=True, text=True)
        self.assertEqual(tiled.returncode, 0, tiled.stderr)
        zcall = self.calls()[-1]
        self.assertEqual(zcall[0], "ZELLIJ")
        self.assertIn("--direction", zcall)
        self.assertEqual(zcall[-5:], [str(ROOT / "bin/cc-remote"), "llm", "btop", "--", "--utf-force"])

        inplace = subprocess.run([launcher, "remote", "llm", "nvtop", "--in-place", "4"],
                                 env=zenv, capture_output=True, text=True)
        self.assertEqual(inplace.returncode, 0, inplace.stderr)
        icall = self.calls()[-1]
        self.assertIn("--in-place", icall)
        self.assertIn("--close-on-exit", icall)
        self.assertNotIn("--close-replaced-pane", icall)
        self.assertEqual(icall[icall.index("--pane-id") + 1], "4")

    def test_waiting_caller_returns_remote_selection_and_runs_in_current_pane(self):
        launcher = str(ROOT / "bin/command-center")
        subprocess.run([launcher, "hosts", "add", "llm", "llm-box", "--tools", "nvtop"],
                       env=self.env, check=True, capture_output=True, text=True)
        zenv = dict(self.env, ZELLIJ="1", CC_TEST_ORIGIN='{"remote":{"host":"llm","tool":"nvtop"}}')
        master, slave = pty.openpty()
        try:
            result = subprocess.run([launcher, "hosts"], env=zenv, stdin=slave, stdout=slave,
                                    stderr=subprocess.PIPE, text=True, timeout=10)
        finally:
            os.close(slave)
            os.close(master)
        self.assertEqual(result.returncode, 0, result.stderr)
        all_calls = self.calls()
        self.assertEqual(all_calls[0][0], "ZELLIJ")
        self.assertIn("--blocking", all_calls[0])
        self.assertEqual(all_calls[-1][-2:], ["llm-box", "nvtop"])

    def test_cc_remote_returns_ssh_exit_code_in_noninteractive_mode(self):
        launcher = str(ROOT / "bin/command-center")
        subprocess.run([launcher, "hosts", "add", "llm", "llm-box", "--tools", "nvtop"],
                       env=self.env, check=True, capture_output=True, text=True)
        result = subprocess.run([str(ROOT / "bin/cc-remote"), "llm", "nvtop"],
                                env=dict(self.env, CC_SSH_EXIT="255"),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 255)


class ServerModeAndHeadlessURLTests(unittest.TestCase):
    def test_server_core_dependency_plan_omits_newsboat_and_lazygit(self):
        def which(name, **kwargs):
            return None if name in ("btop", "newsboat", "lazygit", "fzf") else "/tools/" + name
        with patch.object(setup.shutil, "which", side_effect=which):
            self.assertEqual(
                setup.dependency_plan({"PATH": "/tools"}, tools=setup.SERVER_CORE),
                [["/tools/brew", "install", "btop", "fzf"]],
            )

    def test_headless_ssh_detection_and_osc_url_output(self):
        self.assertFalse(catalogs.is_headless_ssh("darwin", {"SSH_CONNECTION": "1 2 3 4"}))
        with patch.object(catalogs.shutil, "which", return_value=None):
            self.assertTrue(catalogs.is_headless_ssh("linux", {"SSH_CONNECTION": "1 2 3 4", "DISPLAY": ":0"}))
            self.assertTrue(catalogs.is_headless_ssh("linux", {}))
            self.assertFalse(catalogs.is_headless_ssh("linux", {"DISPLAY": ":0"}))

        buffer = io.StringIO()
        buffer.isatty = lambda: True
        with patch.object(catalogs, "is_headless_ssh", return_value=True), \
                patch.object(sys, "stdout", buffer), \
                patch.object(sys.stdin, "isatty", return_value=False), \
                patch.object(catalogs.subprocess, "run", side_effect=AssertionError("Must not run xdg-open")):
            catalogs.open_url("https://github.com/aristocratos/btop")
        rendered = buffer.getvalue()
        self.assertIn("\x1b]52;c;", rendered)
        self.assertIn("\x1b]8;;https://github.com/aristocratos/btop\x1b\\", rendered)


if __name__ == "__main__":
    unittest.main()
