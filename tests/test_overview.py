"""Phase 4 tests: host endpoints/services, concurrent telemetry, llama-server probing, and overview UI."""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
import cc_hosts as hosts
import cc_overview_tui as overview
import cc_profiles as profiles
import cc_telemetry as telemetry


class _FakeLlamaHandler(http.server.BaseHTTPRequestHandler):
    mode = "ok"

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        if self.mode == "loading" and self.path == "/health":
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"loading model"}')
            return
        if self.path == "/health":
            body = b'{"status":"ok"}'
        elif self.path == "/v1/models":
            body = b'{"data":[{"id":"qwen2.5-coder-32b-q4"}]}'
        elif self.path == "/slots":
            body = b'[{"id":0,"is_processing":true},{"id":1,"is_processing":false},{"id":2,"is_processing":false},{"id":3,"is_processing":false}]'
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)


class OverviewAndTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cc-overview-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.reg = hosts.HostRegistry(config_dir=self.base / "config", home=self.base / "home")

    def test_host_endpoints_and_services_crud_and_validation(self):
        self.reg.add_host("llm", "llm-box", name="LLM Inference", role="llm", tools=["nvtop", "btop"])
        self.reg.add_endpoint("llm", "llama-fast", "http://127.0.0.1:8080/")
        self.reg.add_endpoint("llm", "llama-big", "http://100.64.0.10:8081", kind="llama-server")
        self.reg.add_service("llm", "llama-fast.service")
        rec = self.reg.get("llm")
        self.assertEqual([ep["name"] for ep in rec["endpoints"]], ["llama-fast", "llama-big"])
        self.assertEqual(rec["endpoints"][0]["url"], "http://127.0.0.1:8080")
        self.assertEqual(rec["services"], ["llama-fast.service"])

        with self.assertRaisesRegex(ValueError, "already saved"):
            self.reg.add_endpoint("llm", "llama-fast", "http://127.0.0.1:9000")
        self.reg.add_endpoint("llm", "llama-fast", "http://127.0.0.1:9000", replace=True)
        self.assertEqual(self.reg.get("llm")["endpoints"][0]["url"], "http://127.0.0.1:9000")

        with self.assertRaises(ValueError):
            self.reg.add_endpoint("llm", "bad", "ftp://example.com")
        with self.assertRaises(ValueError):
            self.reg.add_service("llm", "bad;rm -rf /")

        self.reg.remove_endpoint("llm", "llama-big")
        self.reg.remove_service("llm", "llama-fast.service")
        rec = self.reg.get("llm")
        self.assertEqual(len(rec["endpoints"]), 1)
        self.assertEqual(rec["services"], [])

    def test_llama_server_http_probe_ok_and_loading(self):
        server = http.server.HTTPServer(("127.0.0.1", 0), _FakeLlamaHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        _FakeLlamaHandler.mode = "ok"
        res = telemetry.probe_http_endpoint({"name": "llama-1", "url": f"http://127.0.0.1:{port}", "kind": "llama-server"})
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["models"], ["qwen2.5-coder-32b-q4"])
        self.assertEqual(res["slots_busy"], 1)
        self.assertEqual(res["slots_total"], 4)

        _FakeLlamaHandler.mode = "loading"
        loading = telemetry.probe_http_endpoint({"name": "llama-1", "url": f"http://127.0.0.1:{port}", "kind": "llama-server"})
        self.assertEqual(loading["status"], "loading")

    def test_collect_all_handles_online_gpu_and_offline_hosts_concurrently(self):
        tools = self.base / "tools"
        tools.mkdir()
        fake_ssh = tools / "ssh"
        fake_ssh.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "target = sys.argv[sys.argv.index('--') + 1]\n"
            "if target == 'offline-box':\n"
            "    sys.stderr.write('ssh: connect to host offline-box: Connection refused\\n')\n"
            "    sys.exit(255)\n"
            "print(json.dumps({\n"
            "    'hostname': 'llm-server', 'cores': 16, 'load': [1.2, 0.9, 0.7],\n"
            "    'cpu_pct': 34.5, 'mem': {'used_gib': 40.0, 'total_gib': 64.0, 'pct': 62.5},\n"
            "    'disk': {'used_gib': 200.0, 'total_gib': 1000.0, 'pct': 20.0}, 'uptime_s': 90000,\n"
            "    'gpus': [{'index': '0', 'name': 'RTX 4090', 'util_pct': 78.0, 'vram_used_mib': 18432.0, 'vram_total_mib': 24576.0, 'vram_pct': 75.0, 'temp_c': 66.0, 'power_w': 280.0}],\n"
            "    'docker': [{'name': 'vllm-proxy', 'status': 'Up 2 days'}],\n"
            "    'services': [{'name': 'llama-1', 'status': 'active'}],\n"
            "    'endpoints': [{'name': 'llama-1', 'url': 'http://127.0.0.1:8080', 'kind': 'llama-server', 'status': 'ok', 'models': ['qwen3-30b'], 'slots_busy': 1, 'slots_total': 4, 'latency_ms': 11}],\n"
            "}))\n"
        )
        fake_ssh.chmod(0o755)
        self.reg.add_host("llm", "llm-box", name="LLM Inference", role="llm", tools=["nvtop", "btop"])
        self.reg.add_endpoint("llm", "llama-1", "http://127.0.0.1:8080")
        self.reg.add_host("games", "offline-box", name="Game Servers", role="games", tools=["btop"])

        env = dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"])
        snap = telemetry.collect_all(host_registry=self.reg, env=env)
        self.assertEqual(snap["schema"], 1)
        self.assertEqual(len(snap["nodes"]), 3)
        by_id = {n["id"]: n for n in snap["nodes"]}
        self.assertTrue(by_id["local"]["online"])
        self.assertTrue(by_id["llm"]["online"])
        self.assertEqual(by_id["llm"]["gpus"][0]["name"], "RTX 4090")
        self.assertEqual(by_id["llm"]["endpoints"][0]["models"], ["qwen3-30b"])
        self.assertFalse(by_id["games"]["online"])
        self.assertIn("Connection refused", by_id["games"]["error"])

        rendered = overview.render_plain_snapshot(snap, show_setup_hint=True)
        self.assertIn("RTX 4090", rendered)
        self.assertIn("qwen3-30b", rendered)
        self.assertIn("OFFLINE", rendered)
        self.assertIn("--setup-tui", rendered)

    def test_overview_cli_json_once_drilldown_and_profile_autostart(self):
        env = dict(os.environ, COMMAND_CENTER_HOME=str(self.base / "state"))
        env.pop("ZELLIJ", None)
        launcher = str(ROOT / "bin/command-center")
        as_json = subprocess.run([launcher, "overview", "--json"], env=env, capture_output=True, text=True)
        self.assertEqual(as_json.returncode, 0, as_json.stderr)
        data = json.loads(as_json.stdout)
        self.assertEqual(data["schema"], 1)
        self.assertTrue(data["nodes"][0]["local"])

        once = subprocess.run([launcher, "overview", "--once"], env=env, capture_output=True, text=True)
        self.assertEqual(once.returncode, 0, once.stderr)
        self.assertIn("AI Hub (Local)", once.stdout)

        # Drill-down builds right-split remote/local commands inside Zellij
        with patch.dict(os.environ, {"ZELLIJ": "1"}):
            self.assertEqual(
                overview.drill_down_command({"id": "llm", "local": False}, "nvtop")[-4:],
                ["llm", "nvtop", "--direction", "right"],
            )
            self.assertEqual(
                overview.drill_down_command({"id": "local", "local": True}, "btop")[-4:],
                ["btop", "--compact", "--direction", "right"],
            )

        # Phase 2 profile classifier marks cc-overview and cc-panel overview as auto_start
        for cmd, argv in ((str(ROOT / "bin/cc-overview"), []), (str(ROOT / "bin/cc-panel"), ["overview"])):
            info = profiles.classify_pane(cmd, argv)
            self.assertEqual(info["mode"], "auto_start")


if __name__ == "__main__":
    unittest.main()
