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

## Planned, not implemented

### Phase 2 — Smart profiles & live save/update
1. **Interactive profile save & update** (`ccenter profile save <name> [--update]`): Arrange panes live in Zellij and save or update named device/role profiles (e.g., `mac-mini`, `laptop`), with automatic backups before overwriting.
2. **Per-pane startup rules**: Automatically mark monitoring tiles (`btop`, `nvtop`, `abtop`, remote monitors, or user-flagged panes) to **auto-start immediately**, while keeping interactive/agent tiles (`opencode`, `hermes`, `pi`, `codex`, shells) remembered and suspended until Enter.
3. **Default profile & Profile Picker**: Set a default profile for post-reboot / fresh launches (`ccenter profile default <name>`) and add a **Profiles…** picker to the menu.

### Phase 3 — New-tile App Picker, Favorites/Categories & Organized App Store
4. **New splits open the Picker/Store by default**: Rebind split shortcuts (`Ctrl+g, Ctrl+p, r/d/n`) to launch the unified App Picker & Store immediately, with **Shell** pinned at the top and `Esc` falling back to an ordinary shell.
5. **Pinned favorites & category grouping**: Upgrade `apps.json` (backward-compatible) to support pinned favorites and categories (*Favorites*, *Remote Servers*, *Monitoring*, *AI Agents*, *Dev & Files*, *Utilities*).
6. **Organized per-app store installs (`~/.local/share/command-center/apps/<name>/`)**: Add GitHub Release binary installation (architecture-matched Linux `x86_64`/`arm64` archives with confirmation) and GitHub repository clone installation into isolated per-app directories, with automatic registration and clean directory-removal uninstall alongside Homebrew.

### Phase 4 — Rich Custom TUIs & Unified 4-Server Overview
7. **Unified 4-Server Overview TUI**: Build a richer custom TUI (e.g., Textual or Bubble Tea) reading the shared `hosts.json` registry to show live health across all 4 servers (AI Hub agents/Obsidian, LLM Inference GPU util/VRAM & both hosted inference endpoints, Media server, Game servers) with one-key drill-down into live `nvtop`/`btop`/logs panes.
8. **Optional rich visual App Store TUI**: Tabbed categories, favorites bar, richer release/README preview, and install progress backed by the same `apps.json` and managed app directories.

### Additional future refinements
- Reviewed `oh-my-pi` palette adapters for full/compact `btop`, Lazygit, and Newsboat, plus optional persistent theme switching with backup/rollback.

## Theme decision — October 14, 2026

Use the user's nine-color interpretation of Oh My Pi `dark-terminal` as an opt-in palette. Keep one source (`config/themes/oh-my-pi.json`) and generate tool-specific adapters with Python's standard library. Ghostty runs locally on the Mac; Debian/Ubuntu servers need terminfo and application/Zellij configuration, not a remote Ghostty installation. See [theme activation and extension](themes.md) and [validation evidence](validation.md).
