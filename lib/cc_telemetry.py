"""Concurrent stdlib-only telemetry collector for local AI hub + SSH-linked sibling servers."""
import concurrent.futures
import json
import os
import platform
import shlex
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from cc import sanitize, tool_env
from cc_hosts import HostRegistry, ssh_target

AGENT_NAMES = ("opencode", "hermes", "pi", "codex", "claude", "abtop")
MAX_HTTP_BYTES = 1024 * 1024

# Self-contained read-only probe executed on Debian/Ubuntu sibling hosts via `python3 -`.
# Accepts one JSON argument: {"services": [...], "loopback_endpoints": [{"name", "url", "kind"}]}.
REMOTE_PROBE_PY = r'''
import json, os, shutil, socket, subprocess, sys, time, urllib.error, urllib.request

spec = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}

def read_cpu():
    try:
        def snap():
            with open("/proc/stat") as f:
                vals = [int(x) for x in f.readline().split()[1:]]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            return sum(vals), idle
        t1, i1 = snap()
        time.sleep(0.15)
        t2, i2 = snap()
        dt = t2 - t1
        return round((1.0 - (i2 - i1) / dt) * 100.0, 1) if dt > 0 else 0.0
    except Exception:
        return None

def read_mem():
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = max(0, total - avail)
        pct = round(used / total * 100.0, 1) if total else 0.0
        return {"used_gib": round(used / 1048576.0, 2), "total_gib": round(total / 1048576.0, 2), "pct": pct}
    except Exception:
        return None

def read_disk():
    try:
        u = shutil.disk_usage("/")
        pct = round(u.used / u.total * 100.0, 1) if u.total else 0.0
        return {"used_gib": round(u.used / (1024**3), 1), "total_gib": round(u.total / (1024**3), 1), "pct": pct}
    except Exception:
        return None

def read_uptime():
    try:
        with open("/proc/uptime") as f:
            return int(float(f.read().split()[0]))
    except Exception:
        return None

def read_gpus():
    smi = shutil.which("nvidia-smi")
    if not smi:
        return []
    try:
        r = subprocess.run(
            [smi, "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3,
        )
        if r.returncode != 0:
            return []
        gpus = []
        for line in r.stdout.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 6:
                continue
            def num(v):
                try:
                    return float(v)
                except ValueError:
                    return None
            mem_used = num(parts[3]) or 0.0
            mem_total = num(parts[4]) or 0.0
            gpus.append({
                "index": parts[0],
                "name": parts[1],
                "util_pct": num(parts[2]),
                "vram_used_mib": round(mem_used, 1),
                "vram_total_mib": round(mem_total, 1),
                "vram_pct": round(mem_used / mem_total * 100.0, 1) if mem_total > 0 else 0.0,
                "temp_c": num(parts[5]),
                "power_w": num(parts[6]) if len(parts) > 6 else None,
            })
        return gpus
    except Exception:
        return []

def read_docker():
    dk = shutil.which("docker")
    if not dk:
        return []
    try:
        r = subprocess.run([dk, "ps", "--format", "{{.Names}}\t{{.Status}}"], capture_output=True, text=True, timeout=3)
        if r.returncode != 0:
            return []
        out = []
        for line in r.stdout.splitlines()[:20]:
            parts = line.split("\t", 1)
            if parts[0].strip():
                out.append({"name": parts[0].strip(), "status": parts[1].strip() if len(parts) > 1 else "running"})
        return out
    except Exception:
        return []

def read_services(names):
    sc = shutil.which("systemctl")
    if not sc or not names:
        return []
    out = []
    for svc in names[:20]:
        try:
            r = subprocess.run([sc, "is-active", svc], capture_output=True, text=True, timeout=2)
            state = (r.stdout.strip() or r.stderr.strip() or "unknown").splitlines()[0]
        except Exception:
            state = "unknown"
        out.append({"name": svc, "status": state})
    return out

def http_json(url, timeout=2.0):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "command-center-tui"})
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read(524288).decode("utf-8", errors="replace"))

def probe_ep(ep):
    base = ep["url"].rstrip("/")
    kind = ep.get("kind", "llama-server")
    t0 = time.monotonic()
    res = {"name": ep["name"], "url": base, "kind": kind, "status": "offline", "models": [], "slots_busy": None, "slots_total": None, "latency_ms": None}
    try:
        if kind in ("llama-server", "openai"):
            try:
                code, h = http_json(base + "/health", 2.0)
                st = str(h.get("status", "ok")) if isinstance(h, dict) else "ok"
                res["status"] = "loading" if "loading" in st.lower() else ("ok" if code == 200 else "degraded")
            except urllib.error.HTTPError as err:
                if err.code == 503:
                    res["status"] = "loading"
                else:
                    raise
            except Exception:
                pass
            try:
                _, m = http_json(base + "/v1/models", 2.0)
                if isinstance(m, dict) and isinstance(m.get("data"), list):
                    res["models"] = [str(item.get("id", "")) for item in m["data"] if isinstance(item, dict) and item.get("id")][:4]
                    if res["status"] == "offline":
                        res["status"] = "ok"
            except Exception:
                pass
            if kind == "llama-server":
                try:
                    _, slots = http_json(base + "/slots", 2.0)
                    if isinstance(slots, list):
                        res["slots_total"] = len(slots)
                        res["slots_busy"] = sum(1 for s in slots if isinstance(s, dict) and s.get("is_processing"))
                except Exception:
                    pass
        elif kind == "ollama":
            _, ps = http_json(base + "/api/ps", 2.0)
            res["status"] = "ok"
            if isinstance(ps, dict) and isinstance(ps.get("models"), list):
                res["models"] = [str(item.get("name", "")) for item in ps["models"] if isinstance(item, dict) and item.get("name")][:4]
        else:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            req = urllib.request.Request(base, headers={"User-Agent": "command-center-tui"})
            with opener.open(req, timeout=2.0) as resp:
                res["status"] = "ok" if 200 <= resp.status < 400 else "degraded"
        res["latency_ms"] = int((time.monotonic() - t0) * 1000)
    except Exception:
        pass
    return res

load = list(os.getloadavg()) if hasattr(os, "getloadavg") else []
print(json.dumps({
    "hostname": socket.gethostname(),
    "cores": os.cpu_count() or 1,
    "load": [round(x, 2) for x in load],
    "cpu_pct": read_cpu(),
    "mem": read_mem(),
    "disk": read_disk(),
    "uptime_s": read_uptime(),
    "gpus": read_gpus(),
    "docker": read_docker(),
    "services": read_services(spec.get("services", [])),
    "endpoints": [probe_ep(ep) for ep in spec.get("loopback_endpoints", [])],
}))
'''


def _is_loopback_url(url):
    try:
        host = (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(url, timeout=2.5):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "command-center-tui"})
    with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
        raw = resp.read(MAX_HTTP_BYTES)
        return resp.status, json.loads(raw.decode("utf-8", errors="replace"))


def probe_http_endpoint(ep, timeout=2.5):
    """Probe a direct LAN/Tailscale llama-server, OpenAI, Ollama, or HTTP endpoint."""
    base = str(ep["url"]).rstrip("/")
    kind = ep.get("kind", "llama-server")
    t0 = time.monotonic()
    result = {
        "name": sanitize(ep["name"]).strip()[:80],
        "url": base,
        "kind": kind,
        "status": "offline",
        "models": [],
        "slots_busy": None,
        "slots_total": None,
        "latency_ms": None,
    }
    try:
        if kind in ("llama-server", "openai"):
            try:
                code, health = _http_json(base + "/health", timeout=timeout)
                st = str(health.get("status", "ok")) if isinstance(health, dict) else "ok"
                result["status"] = "loading" if "loading" in st.lower() else ("ok" if code == 200 else "degraded")
            except urllib.error.HTTPError as err:
                if err.code == 503:
                    result["status"] = "loading"
                else:
                    raise
            except (urllib.error.URLError, OSError, ValueError):
                pass
            try:
                _, models_data = _http_json(base + "/v1/models", timeout=timeout)
                if isinstance(models_data, dict) and isinstance(models_data.get("data"), list):
                    result["models"] = [
                        sanitize(item["id"]).strip()[:80]
                        for item in models_data["data"]
                        if isinstance(item, dict) and item.get("id")
                    ][:4]
                    if result["status"] == "offline":
                        result["status"] = "ok"
            except (urllib.error.URLError, OSError, ValueError):
                pass
            if kind == "llama-server":
                try:
                    _, slots = _http_json(base + "/slots", timeout=timeout)
                    if isinstance(slots, list):
                        result["slots_total"] = len(slots)
                        result["slots_busy"] = sum(1 for s in slots if isinstance(s, dict) and s.get("is_processing"))
                except (urllib.error.URLError, OSError, ValueError):
                    pass
        elif kind == "ollama":
            _, ps = _http_json(base + "/api/ps", timeout=timeout)
            result["status"] = "ok"
            if isinstance(ps, dict) and isinstance(ps.get("models"), list):
                result["models"] = [
                    sanitize(item["name"]).strip()[:80]
                    for item in ps["models"]
                    if isinstance(item, dict) and item.get("name")
                ][:4]
        else:
            req = urllib.request.Request(base, headers={"User-Agent": "command-center-tui"})
            with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
                result["status"] = "ok" if 200 <= resp.status < 400 else "degraded"
        result["latency_ms"] = int((time.monotonic() - t0) * 1000)
    except (urllib.error.URLError, OSError, ValueError):
        pass
    return result


def _local_cpu_pct():
    if Path("/proc/stat").is_file():
        try:
            def snap():
                with open("/proc/stat", encoding="utf-8") as handle:
                    vals = [int(x) for x in handle.readline().split()[1:]]
                idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
                return sum(vals), idle

            t1, i1 = snap()
            time.sleep(0.12)
            t2, i2 = snap()
            dt = t2 - t1
            return round((1.0 - (i2 - i1) / dt) * 100.0, 1) if dt > 0 else 0.0
        except OSError:
            return None
    # Fallback estimate on macOS from 1-min load average / cores
    if hasattr(os, "getloadavg"):
        cores = os.cpu_count() or 1
        return round(min(100.0, os.getloadavg()[0] / cores * 100.0), 1)
    return None


def _local_mem():
    if Path("/proc/meminfo").is_file():
        try:
            info = {}
            with open("/proc/meminfo", encoding="utf-8") as handle:
                for line in handle:
                    parts = line.split()
                    if len(parts) >= 2:
                        info[parts[0].rstrip(":")] = int(parts[1])
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", info.get("MemFree", 0))
            used = max(0, total - avail)
            pct = round(used / total * 100.0, 1) if total else 0.0
            return {"used_gib": round(used / 1048576.0, 2), "total_gib": round(total / 1048576.0, 2), "pct": pct}
        except OSError:
            return None
    return None


def _local_uptime():
    if Path("/proc/uptime").is_file():
        try:
            return int(float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0]))
        except (OSError, ValueError):
            return None
    return None


def _local_agents():
    """Count running local AI agent harness processes without reading any credentials or transcripts."""
    counts = {}
    try:
        res = subprocess.run(["ps", "-eo", "comm=,args="], capture_output=True, text=True, timeout=3)
        if res.returncode != 0:
            return counts
        my_pid = str(os.getpid())
        for line in res.stdout.splitlines():
            low = line.strip().casefold()
            if not low or my_pid in low:
                continue
            tokens = low.split()
            if not tokens:
                continue
            comm = Path(tokens[0]).name
            for agent in AGENT_NAMES:
                if comm == agent or (len(tokens) >= 2 and Path(tokens[1]).name == agent):
                    counts[agent] = counts.get(agent, 0) + 1
                    break
    except (OSError, subprocess.SubprocessError):
        pass
    return counts


def _local_docker(env):
    dk = shutil.which("docker", path=env.get("PATH", ""))
    if not dk:
        return []
    try:
        res = subprocess.run([dk, "ps", "--format", "{{.Names}}\t{{.Status}}"],
                             env=env, capture_output=True, text=True, timeout=3)
        if res.returncode != 0:
            return []
        items = []
        for line in res.stdout.splitlines()[:20]:
            parts = line.split("\t", 1)
            if parts[0].strip():
                items.append({
                    "name": sanitize(parts[0]).strip()[:80],
                    "status": sanitize(parts[1] if len(parts) > 1 else "running").strip()[:80],
                })
        return items
    except (OSError, subprocess.SubprocessError):
        return []


def collect_local(env=None):
    """Collect telemetry for the local AI Hub host."""
    env = env or tool_env()
    t0 = time.monotonic()
    disk_u = shutil.disk_usage("/")
    disk = {
        "used_gib": round(disk_u.used / (1024 ** 3), 1),
        "total_gib": round(disk_u.total / (1024 ** 3), 1),
        "pct": round(disk_u.used / disk_u.total * 100.0, 1) if disk_u.total else 0.0,
    }
    load = [round(x, 2) for x in os.getloadavg()] if hasattr(os, "getloadavg") else []
    return {
        "id": "local",
        "name": "AI Hub (Local)",
        "target": socket.gethostname(),
        "role": "hub",
        "local": True,
        "online": True,
        "error": "",
        "latency_ms": int((time.monotonic() - t0) * 1000),
        "hostname": socket.gethostname(),
        "cores": os.cpu_count() or 1,
        "load": load,
        "cpu_pct": _local_cpu_pct(),
        "mem": _local_mem(),
        "disk": disk,
        "uptime_s": _local_uptime(),
        "gpus": [],
        "endpoints": [],
        "agents": _local_agents(),
        "docker": _local_docker(env),
        "services": [],
        "tools": ["btop", "abtop", "opencode", "hermes", "pi", "codex"],
    }


def collect_remote(host_record, env=None, ssh_timeout=6):
    """Collect system, GPU, Docker, service, and llama-server telemetry from a registered SSH host."""
    env = env or tool_env()
    target = ssh_target(host_record["target"])
    endpoints = list(host_record.get("endpoints", []))
    loopback_eps = [ep for ep in endpoints if _is_loopback_url(ep["url"])]
    direct_eps = [ep for ep in endpoints if not _is_loopback_url(ep["url"])]
    services = list(host_record.get("services", []))

    node = {
        "id": host_record["id"],
        "name": host_record["name"],
        "target": target,
        "role": host_record.get("role", ""),
        "local": False,
        "online": False,
        "error": "",
        "latency_ms": None,
        "hostname": target,
        "cores": None,
        "load": [],
        "cpu_pct": None,
        "mem": None,
        "disk": None,
        "uptime_s": None,
        "gpus": [],
        "endpoints": [],
        "agents": {},
        "docker": [],
        "services": [],
        "tools": sorted(host_record.get("tools", {}).keys()),
    }

    # Probe direct LAN/Tailscale HTTP endpoints independently of SSH so LLM status still shows even if SSH fails.
    direct_results = [probe_http_endpoint(ep) for ep in direct_eps]

    ssh_bin = shutil.which("ssh", path=env.get("PATH", ""))
    if not ssh_bin:
        node["error"] = "ssh binary not installed"
        node["endpoints"] = direct_results
        return node

    spec = json.dumps({"services": services, "loopback_endpoints": loopback_eps})
    cmd = [
        ssh_bin,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=4",
        "-o", "ServerAliveInterval=4",
        "-o", "ServerAliveCountMax=1",
    ]
    if host_record.get("port"):
        cmd += ["-p", str(host_record["port"])]
    cmd += ["--", target, "python3 - " + shlex.quote(spec)]

    t0 = time.monotonic()
    try:
        res = subprocess.run(
            cmd,
            input=REMOTE_PROBE_PY,
            env=env,
            capture_output=True,
            text=True,
            timeout=ssh_timeout,
        )
        elapsed = int((time.monotonic() - t0) * 1000)
        if res.returncode != 0:
            err = sanitize(res.stderr or f"SSH exit {res.returncode}").strip().splitlines()
            node["error"] = (err[-1] if err else f"SSH exit {res.returncode}")[:120]
            node["endpoints"] = direct_results
            return node
        payload = json.loads(res.stdout)
        node["online"] = True
        node["latency_ms"] = elapsed
        for key in ("hostname", "cores", "load", "cpu_pct", "mem", "disk", "uptime_s", "gpus", "docker", "services"):
            if key in payload:
                node[key] = payload[key]
        remote_eps = payload.get("endpoints", []) if isinstance(payload.get("endpoints"), list) else []
        node["endpoints"] = remote_eps + direct_results
    except subprocess.TimeoutExpired:
        node["error"] = "SSH probe timed out"
        node["endpoints"] = direct_results
    except (OSError, ValueError) as error:
        node["error"] = sanitize(str(error)).strip()[:120]
        node["endpoints"] = direct_results
    return node


def collect_all(host_registry=None, env=None):
    """Collect a concurrent telemetry snapshot across the local AI hub and all registered hosts."""
    env = env or tool_env()
    registry = host_registry or HostRegistry(environ=env)
    remote_hosts = registry.hosts()
    nodes = [None] * (1 + len(remote_hosts))

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, 1 + len(remote_hosts))) as pool:
        futures = {pool.submit(collect_local, env): 0}
        for idx, record in enumerate(remote_hosts, start=1):
            futures[pool.submit(collect_remote, record, env)] = idx
        for fut in concurrent.futures.as_completed(futures):
            idx = futures[fut]
            try:
                nodes[idx] = fut.result()
            except Exception as error:
                nodes[idx] = {
                    "id": "unknown",
                    "name": "Error",
                    "target": "",
                    "role": "",
                    "local": idx == 0,
                    "online": False,
                    "error": sanitize(str(error)).strip()[:120],
                }

    return {
        "schema": 1,
        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "nodes": nodes,
    }


def format_uptime(seconds):
    if seconds is None:
        return "—"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"
