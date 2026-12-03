# Workspace customization roadmap

## Vision (November 2026)

Command Center is evolving into a **server-hosted multi-node terminal hub** running on a Debian/Ubuntu AI agent harness & Obsidian server, accessed over SSH from macOS Ghostty (primary) and Windows Terminal / PowerShell (secondary). Plain `zellij` remains stock; users SSH in and run `ccenter` (`command-center`).

The data layer (`hosts.json`, `apps.json`, `profiles/`) stays lightweight and stdlib-only so Phases 1–3 remain fast and zero-dependency over SSH, while allowing richer custom TUIs (such as a unified 4-server overview dashboard) to plug directly into the same registries in Phase 4.

## Available

- **Core workspaces & launcher**: Five starter workspaces and reusable layouts; manual pane split, movement, resizing, floating, and layout export; clean fast-forward `command-center update`.
- **App discovery & four public catalogs**: Fzf app picker and four independently searchable catalogs (Terminal Trove, Awesome TUIs, Awesome CLI/TUI Apps, Homebrew), bounded on-demand downloads, caching, host-local discovery, saved argv launchers, custom search folders, Homebrew install/uninstall, and persistent hide/restore. See [catalogs](catalogs.md) and [app discovery](app-discovery.md).
- **Multi-monitor shared sessions**: Multiple Ghostty windows can SSH in and attach to one shared Zellij session, viewing different tabs on different monitors with independent tab sizing (Zellij 0.45+).
- **Optional unified theme**: `oh-my-pi` shared semantic JSON, generated Ghostty and Zellij adapters, and `command-center --theme oh-my-pi --session NEW_NAME`. See [themes](themes.md).
- **Phase 1 — Server-first hub & multi-server SSH tiles**:
  - `./install.sh --server` installs the lean server core (`zellij`, `btop`, `curl`, `git`, `fzf`) without requiring Ghostty, Newsboat, or Lazygit.
  - SSH/headless URL handling prints clickable OSC 8 links and copies via OSC 52 instead of failing on `xdg-open`.
  - First-class remote host registry (`~/.config/command-center/hosts.json`) with `~/.ssh/config` alias discovery (`command-center hosts`), `command-center remote <host> [tool]`, integration in `command-center apps`, and a resilient `bin/cc-remote` SSH wrapper with keepalives, host-prefixed titles, and graceful interactive reconnect on disconnect/reboot. See [remote hosts](remotes.md).
- **Phase 2 — Smart profiles & auto-start monitoring**:
  - Live profile save/update (`ccenter profile save <name> [--update] [--review] [--default]`), interactive `ccenter profiles` menu (also accessible via **Ctrl+g → a → Profiles…**), and timestamped backups before every update or delete.
  - Smart pane normalization and classification: monitoring tiles (local & remote `auto_start: true` tools) auto-start live; agents/interactive tools stay remembered & suspended; recognized tools typed directly inside shells are captured while ad-hoc shell commands stay clean shells; active theme and pane working directories are preserved.
  - Shared default session (`ccenter`) seeded by your default profile, dedicated per-profile sessions (`ccenter --profile NAME` → `cc-NAME`), and clean EXITED-session reboot into saved profiles after server restarts while live sessions always reattach. See [smart profiles](profiles.md).
- **Phase 3 — New-tile App Picker, Favorites/Categories & Organized App Store**:
  - New splits (`Ctrl+g, Ctrl+p, r / d / n`) open the unified **App Picker + App Store** directly (with **Shell** pinned at the top and `Esc` falling back to a scoped shell), plus `Ctrl+g, Ctrl+p, s` for an instant plain-shell split.
  - Single searchable fzf list sorted by group (`★ Favorites` pinned at top for both local apps and remote tools such as `remote:llm:nvtop`, followed by *Monitoring*, *AI Agents*, *Dev & Files*, *Utilities*, *Remote Servers*, *Profiles*, and *Browse catalogs / App Store…*).
  - Organized per-app installs under `~/.local/share/command-center/apps/<name>/` ([lib/cc_store.py](../lib/cc_store.py)): Homebrew alongside arch-matched **GitHub Release binary** downloads (confirmed, safely extracted, registered with **Launch now**) and **GitHub repo clones** (with README preview and shell option, never auto-running build scripts), plus clean managed-folder removal on Uninstall.

- **Phase 4 (Part 1) — Unified 4-Server Overview TUI**:
  - Concurrent stdlib telemetry collector ([lib/cc_telemetry.py](../lib/cc_telemetry.py)) across the local AI Hub and all hosts in `hosts.json`: CPU/RAM/Disk/uptime, `nvidia-smi` GPU metrics, `llama-server` (`/health`, `/v1/models`, `/slots`) endpoints, active AI agent harnesses, Docker containers, and tracked systemd services — plus `ccenter overview --json` for future frontends (such as a Go Bubble Tea comparison UI).
  - Rich **Textual** dashboard ([lib/cc_overview_tui.py](../lib/cc_overview_tui.py), installed on demand into a private `~/.local/share/command-center/venv/` via `ccenter overview --setup-tui`) with responsive 2-column server cards, `oh-my-pi` styling, mouse + keyboard focus, one-key Zellij drill-down (`n` `nvtop`, `b` `btop`, `s` shell), automatic fallback to a zero-dependency live plain view, and auto-start classification in Phase 2 profiles. See [remote hosts and overview](remotes.md).

- **Phase 4 (Part 2) — Rich Visual Textual App Store TUI**:
  - Tabbed visual App Store ([lib/cc_store_tui.py](../lib/cc_store_tui.py), `ccenter store`, sharing `~/.local/share/command-center/venv/` with `ccenter overview` and falling back cleanly to fzf if not installed): `★ Installed`, `Awesome TUIs`, `Awesome CLI`, `Homebrew`, and `Remote Servers` tabs, live search, detail & GitHub release/README preview pane, confirmation modals for Homebrew / GitHub Release binary / GitHub repo clone installs into `~/.local/share/command-center/apps/<name>/`, managed-folder uninstall, favorite pinning, and one-key tiled/floating Zellij launch.

## Planned, not implemented

### Future comparisons & refinements
1. **Optional Go Bubble Tea frontend comparison**: Alternative compiled frontend consuming `ccenter overview --json` to compare ergonomics and feel side by side with Textual.

### Additional future refinements
- Reviewed `oh-my-pi` palette adapters for full/compact `btop`, Lazygit, and Newsboat, plus optional persistent theme switching with backup/rollback.

## Theme decision — October 14, 2026

Use the user's nine-color interpretation of Oh My Pi `dark-terminal` as an opt-in palette. Keep one source (`config/themes/oh-my-pi.json`) and generate tool-specific adapters with Python's standard library. Ghostty runs locally on the Mac; Debian/Ubuntu servers need terminfo and application/Zellij configuration, not a remote Ghostty installation. See [theme activation and extension](themes.md) and [validation evidence](validation.md).
