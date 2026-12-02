# Smart workspace profiles

Profiles let you arrange your panes interactively inside Zellij, save named setups per device or workflow (such as `mac-mini` and `laptop`), and have monitoring tiles come back online automatically after a server reboot while coding agents stay remembered until you press Enter.

## How profiles map to sessions

- **`ccenter` (default shared session)**: Attaches to the shared `command-center` session. On a Mac Mini with multiple monitors, open multiple Ghostty windows, SSH in, and run `ccenter` in each to view different tabs on different monitors. When the session is fresh or **EXITED** after a server reboot, `ccenter` boots cleanly from your **default profile** (if one is set) so monitoring tiles auto-start immediately.
- **`ccenter --profile NAME` (or `-p NAME`)**: Launches or reattaches a dedicated session (`cc-NAME`, or `--session CUSTOM` if provided). Useful for a compact `laptop` setup without altering your shared main session.
- **Live sessions always reattach**: If a session is already running, `ccenter` reattaches without changing its live arrangement or stopping tools.
- **`ccenter reset`**: Still launches or reattaches the built-in starter workspace in `fresh-start` and is not overridden by your default profile.

## Smart startup classification

When you save a profile from a live Zellij session, Command Center inspects the layout, unwraps internal launcher wrappers, omits transient floating menus, captures each pane's working directory and the session's active theme, and classifies every leaf pane:

| Pane type | Saved behavior |
| --- | --- |
| Local monitors (`btop`, `nvtop`, `abtop`, `htop`, `glances`, `nvitop`, `iotop`, `iftop`) | **Auto-start** immediately on launch |
| Remote tools marked `auto_start: true` in `hosts.json` (e.g. `llm: nvtop`, `media: btop`) | **Auto-start** immediately on launch |
| Coding agents & interactive tools (`opencode`, `hermes`, `pi`, `codex`, `lazygit`, remote shells) | **Remembered & suspended** (`Press Enter to run…`) |
| Recognized agents/monitors/saved apps typed manually in a shell pane | Captured and classified the same way |
| Plain shells & ad-hoc shell commands (`git status`, `ls`, etc.) | **Ready shell** (never re-runs one-off shell commands) |
| Unassigned starter panes | **Suspended** at the app picker |

Pass `--review` when saving to inspect and toggle any pane between `auto-start` and `suspended` before writing.

## Quick start

Arrange your tabs and panes in Zellij, then run from any shell pane (or via **Ctrl+g → a → Profiles…**):

```sh
# Save your multi-monitor default profile
ccenter profile save mac-mini --default

# Save a smaller laptop setup (optionally reviewing pane modes)
ccenter profile save laptop --review

# Update an existing profile after rearranging (automatically writes a backup first)
ccenter profile save mac-mini --update

# Inspect saved profiles and pane startup modes
ccenter profiles --list
ccenter profile show mac-mini

# Change or clear the default profile
ccenter profile default mac-mini
ccenter profile default --clear

# View timestamped backups or delete a profile (also backed up first)
ccenter profile backups mac-mini
ccenter profile delete laptop
```

## Storage & safety

- Profile metadata and the default selection live privately in `~/.config/command-center/profiles.json` (`0600`).
- Rendered KDL layouts live in `~/.local/share/command-center/profiles/<name>.kdl` (`0600`).
- Every `--update` and `delete` writes a timestamped backup into `~/.local/share/command-center/profiles/backups/` before modifying the profile.
- `command-center save-layout` continues to save raw KDL snapshots under `~/.local/share/command-center/layouts/` unchanged.
