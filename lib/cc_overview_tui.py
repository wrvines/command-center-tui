"""Rich Textual 4-server overview dashboard with zero-dependency stdlib fallback and venv manager."""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from cc import ROOT, paths, sanitize, tool_env
from cc_telemetry import collect_all, format_uptime


def venv_python(data_dir=None):
    base = Path(data_dir) if data_dir is not None else paths()[1]
    return base / "venv" / "bin" / "python"


def has_textual(python_bin=None):
    exe = Path(python_bin) if python_bin else Path(sys.executable)
    if not exe.is_file():
        return False
    res = subprocess.run([str(exe), "-c", "import textual"], capture_output=True, text=True, timeout=10)
    return res.returncode == 0


def setup_tui_venv(data_dir=None):
    """Create a private virtualenv under <data>/venv and install Textual cleanly."""
    base = Path(data_dir) if data_dir is not None else paths()[1]
    venv_dir = base / "venv"
    venv_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    py = venv_python(base)
    pip = venv_dir / "bin" / "pip"
    if not py.is_file() or not pip.is_file():
        if venv_dir.exists() and not venv_dir.is_symlink():
            shutil.rmtree(venv_dir)
        print(f"Creating private TUI environment at {venv_dir}…", flush=True)
        res = subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], capture_output=True, text=True)
        if res.returncode != 0:
            if venv_dir.exists() and not venv_dir.is_symlink():
                shutil.rmtree(venv_dir)
            hint = "On Debian/Ubuntu, install python3-venv first: sudo apt install -y python3-venv"
            raise ValueError(f"Could not create venv: {sanitize(res.stderr or res.stdout).strip()}\n{hint}")
    print("Installing Textual into the private Command Center environment…", flush=True)
    res = subprocess.run([str(py), "-m", "pip", "install", "--upgrade", "textual"], check=False)
    if res.returncode != 0:
        raise ValueError("pip install textual failed; check network connectivity or pip availability.")
    print(f"Rich Textual UI ready at {venv_dir}", flush=True)
    return py


def bar(pct, width=14):
    if pct is None:
        return "░" * width + "   — "
    clamped = max(0.0, min(100.0, float(pct)))
    filled = int(round(clamped / 100.0 * width))
    return "█" * filled + "░" * (width - filled) + f" {clamped:4.0f}%"


def drill_down_command(node, action):
    """Build the command-center argv to open a live drill-down tile for a node."""
    launcher = str(ROOT / "bin/command-center")
    in_zellij = bool(os.environ.get("ZELLIJ"))
    if node.get("local"):
        if action == "btop":
            return [launcher, "pane", "btop", "--compact", "--direction", "right"] if in_zellij else [launcher, "run", "btop", "--compact"]
        if action == "nvtop":
            return [launcher, "pane", "nvtop", "--direction", "right"] if in_zellij else [launcher, "run", "nvtop"]
        return [launcher, "pane", "shell", "--direction", "right"] if in_zellij else [launcher, "run", "shell"]
    hid = node["id"]
    if action == "nvtop":
        return [launcher, "remote", hid, "nvtop", "--direction", "right"] if in_zellij else [launcher, "remote", hid, "nvtop"]
    if action == "btop":
        return [launcher, "remote", hid, "btop", "--direction", "right"] if in_zellij else [launcher, "remote", hid, "btop"]
    return [launcher, "remote", hid, "--direction", "right"] if in_zellij else [launcher, "remote", hid]


def render_plain_snapshot(snapshot, show_setup_hint=False):
    """Render a clean zero-dependency terminal summary of all nodes."""
    nodes = snapshot.get("nodes", [])
    online = sum(1 for n in nodes if n.get("online"))
    lines = [
        f"COMMAND CENTER · UNIFIED OVERVIEW  |  {online}/{len(nodes)} online  |  {snapshot.get('collected_at', '')}",
        "=" * 78,
    ]
    for idx, node in enumerate(nodes, start=1):
        role = (node.get("role") or ("hub" if node.get("local") else "server")).upper()
        status = f"ONLINE ({node.get('latency_ms', 0)}ms)" if node.get("online") else f"OFFLINE ({node.get('error', 'unreachable')})"
        up = format_uptime(node.get("uptime_s"))
        lines.append(f"[{idx}] {node['name']} [{role}] ({node.get('target', '')}) — {status} · up {up}")
        if node.get("online"):
            mem = node.get("mem") or {}
            disk = node.get("disk") or {}
            load = "/".join(str(x) for x in node.get("load", [])[:3]) or "—"
            lines.append(f"    CPU  {bar(node.get('cpu_pct'))}   load {load}")
            if mem:
                lines.append(f"    RAM  {bar(mem.get('pct'))}   {mem.get('used_gib', 0):.1f}/{mem.get('total_gib', 0):.1f} GiB")
            if disk:
                lines.append(f"    DISK {bar(disk.get('pct'))}   {disk.get('used_gib', 0):.1f}/{disk.get('total_gib', 0):.1f} GiB")
            for gpu in node.get("gpus", []):
                vused = gpu.get("vram_used_mib", 0) / 1024.0
                vtot = gpu.get("vram_total_mib", 0) / 1024.0
                temp = f"{gpu['temp_c']:.0f}C" if gpu.get("temp_c") is not None else "—"
                pwr = f" {gpu['power_w']:.0f}W" if gpu.get("power_w") is not None else ""
                lines.append(f"    GPU{gpu.get('index', '0')} {bar(gpu.get('util_pct'))}   VRAM {vused:.1f}/{vtot:.1f} GiB · {temp}{pwr} · {gpu.get('name', '')}")
            if node.get("agents"):
                agents = ", ".join(f"{k}×{v}" for k, v in sorted(node["agents"].items()))
                lines.append(f"    AGENTS: {agents}")
            elif node.get("local"):
                lines.append("    AGENTS: idle")
            if node.get("docker"):
                names = ", ".join(c["name"] for c in node["docker"][:6])
                extra = f" (+{len(node['docker']) - 6} more)" if len(node["docker"]) > 6 else ""
                lines.append(f"    DOCKER ({len(node['docker'])}): {names}{extra}")
            if node.get("services"):
                svcs = ", ".join(f"{s['name']}={s['status']}" for s in node["services"])
                lines.append(f"    SERVICES: {svcs}")
        for ep in node.get("endpoints", []):
            models = ", ".join(ep.get("models", [])) or "no model loaded"
            slots = f" · slots {ep['slots_busy']}/{ep['slots_total']}" if ep.get("slots_total") is not None else ""
            lat = f" ({ep['latency_ms']}ms)" if ep.get("latency_ms") is not None else ""
            lines.append(f"    LLM  [{ep.get('status', 'offline').upper():7}] {ep['name']}: {models}{slots}{lat}")
        lines.append("-" * 78)
    if show_setup_hint:
        lines.append("Tip: run 'ccenter overview --setup-tui' once for the rich interactive Textual dashboard.")
    return "\n".join(lines)


def run_plain_loop(interval=5):
    """Live refreshing stdlib overview when Textual is not installed yet."""
    try:
        while True:
            snapshot = collect_all()
            if sys.stdout.isatty():
                sys.stdout.write("\033[2J\033[H")
            print(render_plain_snapshot(snapshot, show_setup_hint=True), flush=True)
            print(f"Auto-refresh every {interval}s · Ctrl+C to exit", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def run_textual_ui(interval=5):
    """Launch the rich interactive Textual 4-server overview dashboard."""
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Grid, VerticalScroll
    from textual.widgets import Footer, Header, Static

    def pct_color(pct):
        if pct is None:
            return "#666666"
        if pct >= 85:
            return "#ff4444"
        if pct >= 65:
            return "#ffff00"
        return "#00ff00"

    def rich_bar(pct, width=16):
        if pct is None:
            return "[#666666]" + ("░" * width) + "   — [/#666666]"
        clamped = max(0.0, min(100.0, float(pct)))
        filled = int(round(clamped / 100.0 * width))
        col = pct_color(clamped)
        return f"[{col}]{'█' * filled}[/{col}][#333333]{'░' * (width - filled)}[/#333333] [{col}]{clamped:4.0f}%[/{col}]"

    class ServerCard(Static, can_focus=True):
        DEFAULT_CSS = """
        ServerCard {
            background: #0a0a0a;
            border: round #333333;
            padding: 1 2;
            height: auto;
            min-height: 11;
        }
        ServerCard:focus {
            border: heavy #00ff00;
            background: #0d120d;
        }
        ServerCard.offline {
            border: round #662222;
        }
        ServerCard.offline:focus {
            border: heavy #ff4444;
        }
        """

        def __init__(self, node_index, node_data, **kwargs):
            super().__init__(**kwargs)
            self.node_index = node_index
            self.node_data = node_data

        def on_mount(self):
            self.update_node(self.node_data)

        def update_node(self, node):
            self.node_data = node
            self.set_class(not node.get("online"), "offline")
            role = (node.get("role") or ("hub" if node.get("local") else "server")).upper()
            online = node.get("online", False)
            dot = "[#00ff00]● ONLINE[/#00ff00]" if online else "[#ff4444]● OFFLINE[/#ff4444]"
            lat = f" [#666666]{node['latency_ms']}ms[/#666666]" if online and node.get("latency_ms") is not None else ""
            up = format_uptime(node.get("uptime_s"))
            title = f"[bold #00aaff][{self.node_index}] {node['name']}[/bold #00aaff] [#00ffcc]{role}[/#00ffcc]"
            subtitle = f"{dot}{lat}  [#666666]{node.get('target', '')} · up {up}[/#666666]"
            lines = [title, subtitle, ""]

            if not online:
                lines.append(f"[#ff4444]{node.get('error') or 'Unreachable'}[/#ff4444]")
            else:
                mem = node.get("mem") or {}
                disk = node.get("disk") or {}
                load = "/".join(str(x) for x in node.get("load", [])[:3]) or "—"
                lines.append(f"[#cccccc]CPU [/#cccccc] {rich_bar(node.get('cpu_pct'))}  [#666666]load {load}[/#666666]")
                if mem:
                    lines.append(
                        f"[#cccccc]RAM [/#cccccc] {rich_bar(mem.get('pct'))}  "
                        f"[#666666]{mem.get('used_gib', 0):.1f}/{mem.get('total_gib', 0):.1f} GiB[/#666666]"
                    )
                if disk:
                    lines.append(
                        f"[#cccccc]DISK[/#cccccc] {rich_bar(disk.get('pct'))}  "
                        f"[#666666]{disk.get('used_gib', 0):.1f}/{disk.get('total_gib', 0):.1f} GiB[/#666666]"
                    )

                for gpu in node.get("gpus", []):
                    vused = gpu.get("vram_used_mib", 0) / 1024.0
                    vtot = gpu.get("vram_total_mib", 0) / 1024.0
                    temp = f"{gpu['temp_c']:.0f}°C" if gpu.get("temp_c") is not None else "—"
                    pwr = f" · {gpu['power_w']:.0f}W" if gpu.get("power_w") is not None else ""
                    lines.append("")
                    lines.append(f"[bold #00ffcc]GPU {gpu.get('index', '0')}[/bold #00ffcc] [#cccccc]{gpu.get('name', '')}[/#cccccc]")
                    lines.append(f"[#cccccc]UTIL[/#cccccc] {rich_bar(gpu.get('util_pct'))}  [#ffff00]{temp}[/#ffff00][#666666]{pwr}[/#666666]")
                    lines.append(f"[#cccccc]VRAM[/#cccccc] {rich_bar(gpu.get('vram_pct'))}  [#666666]{vused:.1f}/{vtot:.1f} GiB[/#666666]")

                if node.get("local"):
                    agents = node.get("agents") or {}
                    if agents:
                        badges = "  ".join(f"[#00ff00]● {k}[/#00ff00]×{v}" for k, v in sorted(agents.items()))
                    else:
                        badges = "[#666666]idle[/#666666]"
                    lines.append(f"\n[bold #00aaff]Agents:[/bold #00aaff] {badges}")

                docker = node.get("docker") or []
                if docker:
                    chips = "  ".join(f"[#00ff00]●[/#00ff00] {c['name']}" for c in docker[:6])
                    more = f" [#666666]+{len(docker) - 6} more[/#666666]" if len(docker) > 6 else ""
                    lines.append(f"\n[bold #00aaff]Docker ({len(docker)}):[/bold #00aaff] {chips}{more}")

                services = node.get("services") or []
                if services:
                    chips = []
                    for svc in services:
                        ok = svc.get("status") == "active"
                        col = "#00ff00" if ok else "#ff4444"
                        chips.append(f"[{col}]● {svc['name']}[/{col}]")
                    lines.append(f"\n[bold #00aaff]Services:[/bold #00aaff] " + "  ".join(chips))

            endpoints = node.get("endpoints") or []
            if endpoints:
                lines.append("\n[bold #00aaff]LLM Inference Engines:[/bold #00aaff]")
                for ep in endpoints:
                    st = ep.get("status", "offline")
                    scol = "#00ff00" if st == "ok" else "#ffff00" if st == "loading" else "#ff4444"
                    models = ", ".join(ep.get("models") or []) or "no model reported"
                    slots = f" · slots {ep['slots_busy']}/{ep['slots_total']}" if ep.get("slots_total") is not None else ""
                    lat_s = f" · {ep['latency_ms']}ms" if ep.get("latency_ms") is not None else ""
                    lines.append(f"  [{scol}]● {ep['name']}[/{scol}] [{scol}][{st.upper()}][/{scol}] {models}[#666666]{slots}{lat_s}[/#666666]")

            self.update("\n".join(lines))

    class CommandCenterOverviewApp(App):
        TITLE = "Command Center · Multi-Server Overview"
        CSS = """
        Screen {
            background: #050505;
            color: #cccccc;
        }
        #status-strip {
            dock: top;
            height: 1;
            background: #111111;
            color: #cccccc;
            padding: 0 2;
        }
        #cards-scroll {
            padding: 1 2;
        }
        #cards-grid {
            grid-size: 2;
            grid-gutter: 1 2;
            height: auto;
        }
        """
        BINDINGS = [
            Binding("r", "refresh_now", "Refresh"),
            Binding("p", "toggle_pause", "Pause"),
            Binding("n", "drill('nvtop')", "nvtop"),
            Binding("b", "drill('btop')", "btop"),
            Binding("s", "drill('shell')", "Shell"),
            Binding("1", "focus_card(1)", "Node 1", show=False),
            Binding("2", "focus_card(2)", "Node 2", show=False),
            Binding("3", "focus_card(3)", "Node 3", show=False),
            Binding("4", "focus_card(4)", "Node 4", show=False),
            Binding("q", "quit", "Quit"),
        ]

        def __init__(self):
            super().__init__()
            self.paused = False
            self.snapshot = None
            self.cards = []

        def compose(self) -> ComposeResult:
            yield Header(show_clock=True)
            yield Static("Loading server telemetry…", id="status-strip")
            with VerticalScroll(id="cards-scroll"):
                yield Grid(id="cards-grid")
            yield Footer()

        def on_mount(self):
            self._adjust_grid()
            self.action_refresh_now()
            self.set_interval(interval, self._tick)

        def on_resize(self):
            self._adjust_grid()

        def _adjust_grid(self):
            grid = self.query_one("#cards-grid", Grid)
            cols = 1 if self.size.width < 104 else 2
            grid.styles.grid_size_columns = cols

        def _tick(self):
            if not self.paused:
                self.action_refresh_now()

        def action_toggle_pause(self):
            self.paused = not self.paused
            self._update_status_strip()

        def action_refresh_now(self):
            self.run_worker(self._fetch_and_apply, exclusive=True, thread=True)

        def _fetch_and_apply(self):
            snap = collect_all()
            self.call_from_thread(self._apply_snapshot, snap)

        def _apply_snapshot(self, snapshot):
            self.snapshot = snapshot
            nodes = snapshot.get("nodes", [])
            grid = self.query_one("#cards-grid", Grid)
            if len(self.cards) != len(nodes):
                grid.remove_children()
                self.cards = []
                for idx, node in enumerate(nodes, start=1):
                    card = ServerCard(idx, node, id=f"card-{idx}")
                    self.cards.append(card)
                    grid.mount(card)
                if self.cards:
                    self.cards[0].focus()
            else:
                for card, node in zip(self.cards, nodes):
                    card.update_node(node)
            self._update_status_strip()

        def _update_status_strip(self):
            strip = self.query_one("#status-strip", Static)
            if not self.snapshot:
                return
            nodes = self.snapshot.get("nodes", [])
            online = sum(1 for n in nodes if n.get("online"))
            state = "[#ffff00]PAUSED[/#ffff00]" if self.paused else f"[#00ff00]LIVE ({interval}s)[/#00ff00]"
            strip.update(
                f"{state}  ·  [#00ffcc]{online}/{len(nodes)} nodes online[/#00ffcc]  ·  "
                f"Updated {self.snapshot.get('collected_at', '')}  ·  "
                f"[#666666]Focus a card, then press n (nvtop), b (btop), or s (shell)[/#666666]"
            )

        def action_focus_card(self, num):
            if 1 <= num <= len(self.cards):
                self.cards[num - 1].focus()

        def _selected_node(self):
            if isinstance(self.focused, ServerCard):
                return self.focused.node_data
            return self.cards[0].node_data if self.cards else None

        def action_drill(self, tool):
            node = self._selected_node()
            if not node:
                return
            cmd = drill_down_command(node, tool)
            if os.environ.get("ZELLIJ"):
                try:
                    subprocess.run(cmd, env=tool_env(), check=True)
                    self.notify(f"Opened {node['name']}: {tool} in new tile")
                except (OSError, subprocess.SubprocessError) as error:
                    self.notify(f"Could not open tile: {error}", severity="error")
            else:
                self.notify("Run inside ccenter (Zellij) for one-key split drill-down", severity="warning")

    CommandCenterOverviewApp().run()
    return 0
