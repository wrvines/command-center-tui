# Agent guide: Personal Terminal Command Center

## Purpose and current stage

Maintain a server-hosted, multi-node terminal command center built from existing tools: Zellij, fzf, btop, and SSH-linked remote TUIs (such as `nvtop` and `btop` on sibling servers), alongside coding-agent panes for OpenCode, Pi, Codex CLI, and Hermes Agent. Newsboat, Lazygit, weather, Yazi, and lazydocker remain supported optional tools; Neovim is not required. Build lightweight Python standard-library and Bash integration scripts first, keeping shared JSON registries clean so richer custom TUIs (such as a unified multi-server overview) can plug onto the same data layer later.

**Direction pivot (November 2026)**: The primary Command Center hub now runs on the user's **Debian/Ubuntu AI agent harness & Obsidian server**, accessed over SSH from macOS **Ghostty** (primary client) and Windows PowerShell / Windows Terminal (secondary client). Local Zellij was uninstalled on macOS. Keep macOS, Linux, and WSL portability and all reversible installer/ownership guarantees intact, while treating the headless Debian/Ubuntu server hub as the primary target.

Platform entry points support Debian/Ubuntu Linux and macOS with `install.sh` / `uninstall.sh` (including `./install.sh --server` for headless server hubs), and Windows through WSL 2 with `install.ps1` / `uninstall.ps1`. See `docs/install.md`. Homebrew (including Linuxbrew) installs missing core tools; `--no-dependencies` supports existing distro-managed tools and GitHub binaries. Python 3.9+, Git, and (for automatic dependencies) Homebrew are prerequisites. Preserve the v1 ownership manifest format so existing installs remain reversible.

This lowercase `agent.md` is the requested human-readable maintenance guide. The root `AGENTS.md` points here for agent environments that discover the uppercase filename.

## Working context

- Repository checkout (development Mac): `/Users/williamvines/Documents/Projects/command-center-tui` (originally created at `/Users/williamvines/Documents/ChatGPT/command-center`).
- Primary runtime host: Debian/Ubuntu **AI agent harness & Obsidian server** with Homebrew (Linuxbrew) and GitHub binaries available.
- Homelab fleet (4 Debian/Ubuntu servers reachable via SSH over LAN or Tailscale):
  1. **AI agent harness & Obsidian server** — primary `ccenter` hub.
  2. **LLM inference server** — runs two hosted LLM inference engines; monitored via `nvtop`, `btop`, etc.
  3. **Media server** — media services and monitoring.
  4. **Game servers host** — game server monitoring and management.
- Primary client: macOS with Ghostty (SSH into the AI hub, then run `ccenter`; multiple Ghostty windows can attach to one shared Zellij session with different tabs per monitor). Secondary client: Windows PowerShell / Windows Terminal.
- Local Zellij is uninstalled on macOS; local macOS tests run the Python behavior suite (`unittest`), while native Zellij PTY smoke checks run on Linux/CI or directly on the server.
- Optional theme milestone (`config/themes/oh-my-pi.json`, `scripts/themes.py`, `--theme oh-my-pi`): preserve baseline and opt-in theme generation; keep generated files in sync. See `docs/themes.md`.
- Existing coding agents / Hermes: reuse existing installations and authentication; never auto-start them or read/copy credentials.
- Reinspect relevant paths and CLI versions on target hosts before changing host-specific integrations; README version snapshots can age.

## Required outcome

- **Plain SSH → `ccenter`**: Users SSH normally into the server and explicitly run `ccenter` (or `command-center`) to launch or reattach. Plain `zellij` remains an untouched separate command for stock Zellij. Never auto-start Command Center from shell startup files or Ghostty. Detaching returns to the ordinary SSH shell while keeping tools running.
- **Shared multi-monitor sessions & smart profiles (Phase 2)**: `ccenter` attaches to the shared `command-center` session (seeded by the configured default profile when fresh or EXITED after reboot); `ccenter --profile NAME` launches/reattaches a dedicated `cc-NAME` session. Live sessions always reattach untouched. Saving/updating profiles (`lib/cc_profiles.py`, `profiles.json`, `~/.local/share/command-center/profiles/<name>.kdl`) always writes timestamped `0600` backups before updating or deleting, preserves pane working directories and active theme (`CC_THEME`), omits transient floating menus, auto-starts monitoring tiles (local & remote `auto_start: true`), keeps agents/interactive tools suspended, captures recognized tools typed inside shells while leaving ad-hoc shell commands as clean shells, and supports `--review` overrides. `ccenter reset` stays independent of default profiles.
- **Multi-server SSH tiles (Phase 1)**: Provide a private host registry (`~/.config/command-center/hosts.json`) referencing `~/.ssh/config` host aliases (never storing SSH keys or passwords), `command-center hosts` / `command-center remote` CLI commands, integration into `command-center apps`, and a resilient `bin/cc-remote` wrapper with PTY allocation, keepalives, host-prefixed pane titles (`<host>: <tool>`), and graceful interactive reconnect on disconnect/reboot.
- **Headless SSH-friendly behavior (Phase 1)**: `./install.sh --server` installs the lean server core (`zellij`, `btop`, `curl`, `git`, `fzf`) without requiring Ghostty, Newsboat, or Lazygit. Over SSH without a GUI display, opening URLs from catalogs prints a clickable OSC 8 link and copies via OSC 52 instead of failing on `xdg-open`.
- **New-tile App Picker, Favorites/Categories & Organized App Store (Phase 3)**: New splits (`Ctrl+g, Ctrl+p, r / d / n`) launch `cc-panel apps` (unified App Picker + Store, with `Shell` at the top and `Esc` falling back to `cc-shell`), while `Ctrl+g, Ctrl+p, s` opens an instant plain-shell split. `apps.json` (backward-compatible schema 1) supports `favorites` (local apps and `remote:HOST:TOOL`), `categories` (`Monitoring`, `AI Agents`, `Dev & Files`, `Utilities`), and `managed_dir` apps under `~/.local/share/command-center/apps/<name>/`. `lib/cc_store.py` handles arch-matched GitHub Release binary downloads (HTTPS-pinned, safe archive extraction rejecting traversal/symlinks/bombs) and shallow `git clone` with `core.hooksPath=/dev/null` (never auto-executing build scripts), plus strict confined folder removal on uninstall.
- **Unified 4-Server Overview TUI (Phase 4, Part 1)**: `lib/cc_telemetry.py` concurrently polls the local AI Hub (system stats, active coding agents, Docker) and all SSH hosts in `hosts.json` (`BatchMode=yes`, bounded timeouts, `nvidia-smi` GPUs, `llama-server` `/health` + `/v1/models` + `/slots` via direct HTTP or SSH loopback, Docker containers, and tracked systemd services). `lib/cc_overview_tui.py` and `bin/cc-overview` provide a rich Textual dashboard (installed optionally into private `~/.local/share/command-center/venv/` via `ccenter overview --setup-tui`) with one-key Zellij drill-down (`n`/`b`/`s`), a zero-dependency live plain fallback, `--json` output for future frontends (e.g., Go Bubble Tea), and auto-start classification in Phase 2 profiles.
- **Rich Visual Textual App Store (Phase 4, Part 2)**: `lib/cc_store_tui.py` and `bin/cc-store` (`ccenter store`) share the private `~/.local/share/command-center/venv/` Textual environment with `ccenter overview` (falling back cleanly to the fzf menu if Textual is absent). Provides 5 tabs (`★ Installed`, `Awesome TUIs`, `Awesome CLI`, `Homebrew`, `Remote Servers`), live search, escaped Rich markup detail inspector, async GitHub release/README preview, confirmation modals for Homebrew / GitHub Release binary / GitHub repo clone installs into `~/.local/share/command-center/apps/<name>/`, managed-folder uninstall, pinning, and direct Zellij tile launching.
- **Upcoming ideas**: See `docs/roadmap.md` for optional Go Bubble Tea frontend comparison consuming `ccenter overview --json` and additional app theme adapters.

`command-center reset` remains the shortcut for `command-center --session fresh-start` (reusing an existing `fresh-start` session and preserving other sessions and tool preferences).

`command-center update` (also `ccenter update`) pulls the launcher's permanent checkout from any working directory using its configured branch upstream and a fast-forward-only pull. Require a clean tree including untracked files, an attached branch, and an upstream; never auto-stash, merge, or rebase local work. Source-only update; refresh integrations explicitly with `./install.sh --server --no-dependencies` (or `./install.sh --no-dependencies`).

Keep expensive commands suspended unless explicitly configured as auto-start monitoring. Use native Zellij facilities for floating panels, navigation, layout export, and resurrection. Keep bundled plugins and locked mode to pass coding-agent shortcuts through. Zellij 0.45.1+ requires the explicit scoped config-dir supplied by the launcher to restore cached layouts; preserve that alongside the explicit config file.

## Configuration ownership

Inspect before writing. Existing user files are authoritative. On macOS where Ghostty integration is used, preserve both `config` and `config.ghostty` under `~/Library/Application Support/com.mitchellh.ghostty/` with backups first.

Keep source configuration in this repository and prefer explicit configuration arguments from the launcher. Do not replace the global Zellij configuration or globally redirect XDG paths. Separate tracked defaults from private preferences, remote hosts (`hosts.json`), app registrations (`apps.json`), RSS URLs, caches, read-state, backups, and runtime metadata.

Linux/WSL uses XDG config/data/cache directories (`~/.config/command-center`, `~/.local/share/command-center`, `~/.cache/command-center`) and the user's shell; render a scoped platform config without `/bin/zsh` or `pbcopy`. Publish only source/default configuration; exclude logs, caches, databases, auth, private host inventories, and backups.

Make installation idempotent. Record prior file existence, backups, managed edits, and installed checksums in a local manifest. Never overwrite an existing executable or symlink without inspecting ownership. Rollback removes only this project's changes; detect later user edits and stop rather than overwrite them. Preserve user-installed packages.

## Remote hosts, Hermes, and operations

- **Remote hosts (`lib/cc_hosts.py`, `bin/cc-remote`)**: Reference existing `~/.ssh/config` aliases or `user@host` targets. Never read, copy, log, or store SSH private keys, passphrases, or remote credentials. Reject option-like targets (leading `-`), whitespace, control characters, and symlinked registries. Always pass `--` before the SSH destination and quote remote argv safely with `shlex.join` without local shell interpolation.
- **Hermes**: Start each Hermes pane as a distinct conversation. Never use `--continue` or `--resume latest` across all panes. Resume by a specific session ID. Do not read, copy, log, or commit Hermes `.env`, authentication files, provider secrets, or conversation databases.
- **Operations**: Keep container panels optional until a CLI and reachable engine exist. Project builds, services, log streams, and Docker contexts must be explicit choices rather than guessed startup commands.

## Performance and failure behavior

- **App discovery & catalogs (`lib/cc_apps.py`, `lib/cc_catalogs.py`)**: Keep Terminal Trove, Awesome TUIs, Awesome CLI/TUI Apps, and Homebrew sources separate. Fetch only on demand with HTTPS pinning, `--disable`, and time/size limits, keeping last-good private caches. Never bypass Cloudflare/browser challenges or substitute another source under Terminal Trove's name. Sanitize terminal output and URLs; treat downloaded text strictly as data. Ignore user fzf startup execution hooks (`FZF_DEFAULT_OPTS*`, `FZF_DEFAULT_COMMAND`). Keep atomic writes and strict argument arrays in `apps.json` and `hosts.json`.
- **Current-pane routing**: Preserve waiting-caller return-selection (`new-pane --blocking` + private temp `selection.json`) for typed `command-center apps` and validated native `--in-place --pane-id ID --close-on-exit` (never `--close-replaced-pane`) for owned floating menus (`Ctrl+g → a`). Never inject commands into another running pane.
- **Automatic pane titles**: Keep fixed names out of built-in pane nodes and default `pane` commands, while setting informative OSC 2 titles for remote SSH tiles (`<host>: <tool>`). Preserve user `ZDOTDIR`, startup order, `PROMPT_COMMAND`, `DEBUG` traps, and manual pane names.
- **Fallbacks**: Missing optional programs leave a useful shell and actionable message. Handle paths with spaces, launch from arbitrary directories, preserve exit status, and reject nested Zellij sessions. Avoid `eval` for user-supplied commands or layout values.

## Verification and documentation

Validate with syntax checks, theme drift checks, native tool config checks (skipping Ghostty/Newsboat gracefully when absent on headless servers), the Python `unittest` behavior suite, and real PTY smoke tests where Zellij is installed (including Linux/macOS CI).

Distinguish live-session persistence from reconstruction after reboot: Zellij cannot restore process memory. Do not force-run resurrected interactive/agent commands. Update `README.md`, `docs/roadmap.md`, `docs/remotes.md`, and `docs/validation.md` as each phase lands, explicitly labeling tested vs. untested environments (e.g., local Mac without Zellij vs. server/CI checks).
