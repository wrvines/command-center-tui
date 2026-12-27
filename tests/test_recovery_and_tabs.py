"""Exit recovery prompts in cc-panel/cc-remote and multi-monitor tab helpers."""
import json
import os
import pty
import select
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def run_with_pty(cmd, env, responses=(), timeout=10):
    """Run cmd inside a PTY, feeding responses when prompts appear."""
    master, slave = pty.openpty()
    proc = subprocess.Popen(cmd, env=env, stdin=slave, stdout=slave, stderr=slave, close_fds=True)
    os.close(slave)
    output = bytearray()
    sent = 0
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            rlist, _, _ = select.select([master], [], [], 0.1)
            if rlist:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                output.extend(chunk)
                if sent < len(responses):
                    prompt_token, reply = responses[sent]
                    if prompt_token in output:
                        os.write(master, reply)
                        sent += 1
            elif proc.poll() is not None:
                break
        proc.wait(timeout=max(0.5, deadline - time.monotonic()))
    finally:
        os.close(master)
        if proc.poll() is None:
            proc.kill()
    return proc.returncode, output.decode("utf-8", errors="replace")


class RecoveryAndTabTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-rec-tab-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.tools = self.base / "tools"
        self.tools.mkdir()
        self.log = self.base / "log.jsonl"
        self.env = dict(
            os.environ,
            COMMAND_CENTER_HOME=str(self.base / "state"),
            CC_TEST_LOG=str(self.log),
            PATH=str(self.tools) + os.pathsep + os.environ["PATH"],
        )
        self.env.pop("ZELLIJ", None)

    def _make_fake_tool(self, name):
        path = self.tools / name
        path.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CC_TEST_LOG'], 'a') as f:\n"
            f"    f.write(json.dumps(['{name}', *sys.argv[1:]]) + '\\n')\n"
            "sys.exit(int(os.environ.get('CC_TOOL_EXIT', '0')))\n"
        )
        path.chmod(0o755)
        return path

    def _calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def test_cc_panel_restart_and_close_on_clean_exit(self):
        self._make_fake_tool("pi")
        rc, out = run_with_pty(
            [str(ROOT / "bin/cc-panel"), "pi"],
            self.env,
            responses=[
                (b"Action: [Enter] Restart", b"\n"),
                (b"Restart", b"q\n"),
            ],
        )
        self.assertEqual(rc, 0, out)
        # First run + one Enter restart = 2 invocations of pi.
        self.assertEqual(len(self._calls()), 2)
        self.assertIn("[cc-panel] pi exited (status 0).", out)

    def test_cc_panel_no_prompt_bypasses_recovery(self):
        self._make_fake_tool("pi")
        env = dict(self.env, CC_PANEL_NO_PROMPT="1")
        rc, out = run_with_pty([str(ROOT / "bin/cc-panel"), "pi"], env)
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self._calls()), 1)
        self.assertNotIn("Action:", out)

    def test_cc_remote_prompts_on_clean_tool_exit_and_not_shell_exit(self):
        launcher = str(ROOT / "bin/command-center")
        self._make_fake_tool("ssh")
        subprocess.run(
            [launcher, "hosts", "add", "llm", "llm-box", "--tools", "nvtop"],
            env=self.env, check=True, capture_output=True, text=True,
        )
        rc, out = run_with_pty(
            [str(ROOT / "bin/cc-remote"), "llm", "nvtop"],
            self.env,
            responses=[
                (b"Action: [Enter] Restart", b"\n"),
                (b"Local shell", b"q\n"),
            ],
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self._calls()), 2)
        self.assertIn("exited.", out)

        # Remote shell exiting cleanly with 0 closes immediately without prompting.
        self.log.unlink()
        rc_shell, out_shell = run_with_pty(
            [str(ROOT / "bin/cc-remote"), "llm"],
            self.env,
        )
        self.assertEqual(rc_shell, 0, out_shell)
        self.assertEqual(len(self._calls()), 1)
        self.assertNotIn("Action:", out_shell)

    def test_rename_tab_command_and_validation(self):
        fake_zellij = self.tools / "zellij"
        fake_zellij.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CC_TEST_LOG'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        )
        fake_zellij.chmod(0o755)
        launcher = str(ROOT / "bin/command-center")
        zenv = dict(self.env, ZELLIJ="1")

        ok = subprocess.run([launcher, "rename-tab", "LLM Ops"], env=zenv, capture_output=True, text=True)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(self._calls()[-1][-3:], ["action", "rename-tab", "LLM Ops"])

        bad_empty = subprocess.run([launcher, "rename-tab", "   "], env=zenv, capture_output=True, text=True)
        self.assertNotEqual(bad_empty.returncode, 0)

        bad_flag = subprocess.run([launcher, "rename-tab", "-bad"], env=zenv, capture_output=True, text=True)
        self.assertNotEqual(bad_flag.returncode, 0)

    def test_attach_with_tab_name_and_index(self):
        fake_zellij = self.tools / "zellij"
        fake_zellij.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "with open(os.environ['CC_TEST_LOG'], 'a') as f:\n"
            "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
            "if 'list-sessions' in sys.argv:\n"
            "    print('command-center [Created 1m ago]')\n"
            "elif 'query-tab-names' in sys.argv:\n"
            "    print('DEV\\nSYSTEM\\nAGENTS\\nNEWS & WEATHER\\nOPERATIONS')\n"
        )
        fake_zellij.chmod(0o755)
        launcher = str(ROOT / "bin/command-center")

        rc, out = run_with_pty([launcher, "--tab", "agents"], self.env)
        self.assertEqual(rc, 0, out)
        calls = self._calls()
        self.assertTrue(any(c[-2:] == ["go-to-tab-name", "AGENTS"] for c in calls), calls)
        self.assertEqual(calls[-1][-2:], ["attach", "command-center"])

        self.log.unlink()
        rc2, out2 = run_with_pty([launcher, "--tab", "3"], self.env)
        self.assertEqual(rc2, 0, out2)
        calls2 = self._calls()
        self.assertTrue(any(c[-2:] == ["go-to-tab", "3"] for c in calls2), calls2)
        self.assertEqual(calls2[-1][-2:], ["attach", "command-center"])


if __name__ == "__main__":
    unittest.main()
