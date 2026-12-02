# Remote hosts and multi-server SSH tiles

Command Center can run on your primary Debian/Ubuntu server hub (for example, an AI agent harness server) and open dedicated Zellij tiles into sibling servers over LAN or Tailscale using SSH—such as `nvtop` or `btop` on an LLM inference server, or system/service monitors on media and game servers.

## How it works

- Remote hosts are stored privately in `~/.config/command-center/hosts.json` (`$XDG_CONFIG_HOME/command-center/hosts.json`).
- Hosts reference your existing `~/.ssh/config` aliases or `user@host` destinations. Command Center never reads, stores, or copies SSH private keys or passphrases.
- Tiles run through `bin/cc-remote`, which:
  - Allocates a remote PTY (`ssh -t`) for interactive TUIs like `nvtop` and `btop`.
  - Sets SSH keepalives (`ServerAliveInterval=15`, `ServerAliveCountMax=3`) and a connection timeout (`ConnectTimeout=10`).
  - Sets the pane title to `<host>: <tool>` (for example, `llm: nvtop`).
  - Handles disconnects and server reboots gracefully: if SSH drops or fails, the tile stays open with a recovery prompt:
    - **Enter** — Reconnect now
    - **r** — Auto-retry every 5 seconds until the server comes back online
    - **s** — Drop into a local shell in this pane
    - **q** — Close the pane

When you quit a remote tool cleanly (exit status `0`), the wrapper exits cleanly so `--in-place` / `--close-on-exit` panes return to your previous shell or app automatically.

## Quick start (CLI)

List host aliases already defined in `~/.ssh/config`:

```sh
ccenter hosts ssh-config
```

Register your servers and common tools (for example, an LLM inference box, media server, and game server):

```sh
ccenter hosts add llm llm-server \
  --name "LLM Inference" \
  --role llm \
  --description "Two hosted LLM inference engines" \
  --tools nvtop,btop

ccenter hosts add media media-server --name "Media Server" --role media --tools btop
ccenter hosts add games game-server --name "Game Servers" --role games --tools btop
```

Add a custom remote command or log stream to a host:

```sh
ccenter hosts add-tool llm vllm-logs --name "vLLM logs" --auto-start -- journalctl -u vllm -f
ccenter hosts add-tool media containers --name "Lazydocker" -- lazydocker
```

List registered hosts and tools:

```sh
ccenter hosts --list
```

## Opening remote tiles

From inside Command Center (or an ordinary shell):

```sh
# Open in the current terminal / pane:
ccenter remote llm nvtop
ccenter remote llm              # Remote interactive shell

# Open in a new Zellij tile or floating pane:
ccenter remote llm nvtop --direction right
ccenter remote llm btop --direction down
ccenter remote media btop --floating
```

Or use the interactive menu:

- Press **Ctrl+g → a** (or run `ccenter apps`) and choose **Remote servers…**, OR
- Run **`ccenter hosts`** directly from any pane to browse hosts, import from `~/.ssh/config`, add/remove tools, and launch tiles (tiled, floating, or current pane).

## Auto-start flags (ready for Phase 2 profiles)

Monitoring tools (`nvtop`, `btop`, `htop`, `abtop`, `glances`, `nvitop`, `iotop`, `iftop`) are automatically tagged `auto_start: true` when added to a host. You can override this per tool with `--auto-start` or `--suspended` on `ccenter hosts add-tool`. Phase 2 workspace profiles will use this flag to auto-start monitoring tiles while keeping interactive tools suspended on Enter.

## Managing and removing hosts

```sh
ccenter hosts remove-tool llm vllm-logs
ccenter hosts remove games
```

Removing a host or tool only updates `hosts.json`; it never modifies `~/.ssh/config` or touches the remote server.

## Unified 4-Server Overview dashboard (`ccenter overview`)

Command Center includes a unified multi-server overview dashboard that polls your local AI Hub and all registered sibling servers concurrently over SSH + direct HTTP:

- **System health across all nodes**: CPU %, RAM, Disk, load average, uptime, and latency.
- **LLM Inference Server**: Per-GPU utilization, VRAM, temperature, and power via `nvidia-smi`, plus live `llama-server` health (`/health`), loaded model(s) (`/v1/models`), and active/total slots (`/slots`).
- **AI Hub (Local)**: Active coding agent harness counts (`opencode`, `hermes`, `pi`, `codex`, `claude`, `abtop`).
- **Media & Game Servers**: Running Docker containers (`docker ps`) and optional tracked systemd services.
- **One-key Zellij drill-down**: Focus any server card (click or press `1–4` / `Tab`) and press **`n`** (`nvtop`), **`b`** (`btop`), or **`s`** (`shell`) to split open a live tile into that server.

Register your two hosted `llama-server` endpoints and any systemd services:

```sh
# Loopback URLs (127.0.0.1 / localhost) are probed over the host's SSH session;
# LAN / Tailscale URLs are probed directly over HTTP.
ccenter hosts add-endpoint llm llama-fast http://127.0.0.1:8080
ccenter hosts add-endpoint llm llama-big  http://127.0.0.1:8081
ccenter hosts add-service media jellyfin
ccenter hosts add-service games minecraft
```

Launch the overview:

```sh
# Install the rich interactive Textual UI once into a private venv (~/.local/share/command-center/venv/):
ccenter overview --setup-tui

# Launch the rich dashboard (falls back automatically to a zero-dependency live view if not installed yet):
ccenter overview

# Open in a right split inside Zellij (automatically saved as auto-start in Phase 2 profiles!):
ccenter overview --direction right

# Headless JSON snapshot (for scripts or alternative frontends like a future Bubble Tea UI):
ccenter overview --json
```

## Tips for SSH over Ghostty / Tailscale

- Define short aliases in `~/.ssh/config` on your hub server (e.g., `Host llm-server`, `HostName 100.x.y.z`, `User ...`) and verify passwordless key auth (`ssh llm-server true`) before opening remote tiles.
- If a remote server lacks `xterm-ghostty` terminfo, install it once for your account on that host (see [themes and terminfo](themes.md#debian-lenovo-over-ssh)), or set `SetEnv TERM=xterm-256color` for that host in `~/.ssh/config`.
