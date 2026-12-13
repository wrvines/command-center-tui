"""Smart workspace profiles: live layout capture, auto-start monitoring, backups, and defaults."""
import datetime
import fcntl
import json
import os
import re
import shlex
import tempfile
from pathlib import Path

from cc import ROOT, kdl_string, paths, sanitize, tool_env, valid_name
from cc_apps import BUILTINS, Registry, app_id
from cc_hosts import DEFAULT_AUTO_START_TOOLS, HostRegistry

THEMES = ("command-center", "oh-my-pi")
LOCAL_MONITOR_TOOLS = frozenset(DEFAULT_AUTO_START_TOOLS)
SHELL_NAMES = frozenset({"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "cc-shell"})
ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*\Z")
DEFAULT_SWAP_LAYOUTS_KDL = '''    swap_tiled_layout name="vertical-stack" {
        tab {
            pane split_direction="horizontal" {
                children
            }
        }
    }
    swap_tiled_layout name="side-by-side" {
        tab {
            pane split_direction="vertical" {
                children
            }
        }
    }
    swap_tiled_layout name="accordion" {
        tab {
            pane stacked=true {
                children
            }
        }
    }
'''


def ensure_swap_layouts(layout_text):
    """Ensure saved profiles include swap_tiled_layout definitions for one-key pane rearranging."""
    if "swap_tiled_layout" in layout_text:
        return layout_text
    close = layout_text.rfind("}")
    if close == -1:
        return layout_text
    prefix = layout_text[:close]
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + DEFAULT_SWAP_LAYOUTS_KDL + layout_text[close:]


def _parse_kdl_tokens(text):
    """Tokenize a KDL fragment into words/quoted strings/key=value pairs, ignoring comments."""
    tokens = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in " \t\r\n;":
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == '"':
            val, i = _read_kdl_string(text, i)
            tokens.append(('str', val))
            continue
        start = i
        while i < n and text[i] not in ' \t\r\n;{}="':
            if text[i] == "/" and i + 1 < n and text[i + 1] == "/":
                break
            i += 1
        word = text[start:i]
        if i < n and text[i] == "=":
            i += 1
            if i < n and text[i] == '"':
                val, i = _read_kdl_string(text, i)
                tokens.append(('prop', word, val, True))
            else:
                vstart = i
                while i < n and text[i] not in " \t\r\n;{}":
                    i += 1
                tokens.append(('prop', word, text[vstart:i], False))
        elif word:
            tokens.append(('bare', word))
    return tokens


def _read_kdl_string(text, start):
    """Read a double-quoted KDL string starting at index `start` (the opening quote)."""
    i = start + 1
    n = len(text)
    out = []
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 1
            if i >= n:
                break
            esc = text[i]
            if esc == "n":
                out.append("\n")
            elif esc == "r":
                out.append("\r")
            elif esc == "t":
                out.append("\t")
            elif esc in ('"', "\\", "/"):
                out.append(esc)
            elif esc == "u" and i + 1 < n and text[i + 1] == "{":
                end = text.find("}", i + 2)
                if end != -1:
                    try:
                        out.append(chr(int(text[i + 2:end], 16)))
                        i = end
                    except ValueError:
                        out.append("u")
                else:
                    out.append("u")
            else:
                out.append(esc)
            i += 1
        elif ch == '"':
            return "".join(out), i + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), i


def _find_matching_brace(text, open_index):
    """Return index of matching '}' for '{' at open_index, respecting quotes and // comments."""
    depth = 0
    i = open_index
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            _, i = _read_kdl_string(text, i)
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _strip_comments_and_strings(text):
    """Return text with string literals and comments masked so structural keyword checks are safe."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            _, i = _read_kdl_string(text, i)
            out.append('""')
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _extract_args_from_body(body):
    """Extract args list from a leaf pane's `{ ... }` body if present."""
    for line in body.splitlines():
        tokens = _parse_kdl_tokens(line)
        if tokens and tokens[0] == ('bare', 'args'):
            return [tok[1] for tok in tokens[1:] if tok[0] in ('str', 'bare')]
    return []


def _extract_non_args_body_lines(body):
    """Preserve any non-`args` lines inside a leaf pane block (rare, e.g. custom properties)."""
    kept = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        tokens = _parse_kdl_tokens(stripped)
        if tokens and tokens[0] == ('bare', 'args'):
            continue
        kept.append(line)
    return kept


def _unwrap_env(command, args):
    """Strip `/usr/bin/env KEY=VAL ...` wrapper injected by `command-center pane` / `remote`."""
    if not command:
        return command, list(args)
    if Path(command).name == "env":
        idx = 0
        while idx < len(args) and (args[idx] == "--" or ENV_ASSIGN.fullmatch(args[idx])):
            if args[idx] == "--":
                idx += 1
                break
            idx += 1
        if idx < len(args):
            return args[idx], list(args[idx + 1:])
    return command, list(args)


def _recognize_shell_foreground(terminal_command, app_registry=None, host_registry=None):
    """Recognize known agents, monitors, or registered apps typed directly inside a shell pane."""
    if not terminal_command or not isinstance(terminal_command, str):
        return None
    try:
        parts = shlex.split(terminal_command)
    except ValueError:
        return None
    if not parts:
        return None
    # Unwrap `/usr/bin/env ...` if present
    cmd, rest = _unwrap_env(parts[0], parts[1:])
    if not cmd:
        return None
    base = Path(cmd).name.casefold()
    if base in SHELL_NAMES or base in ("login", "su", "sudo"):
        return None
    # Already a command-center helper?
    if base == "cc-panel" and rest:
        return (str(ROOT / "bin/cc-panel"), rest)
    if base == "cc-remote" and rest:
        return (str(ROOT / "bin/cc-remote"), rest)
    if base in ("command-center", "ccenter") and len(rest) >= 2 and rest[0] == "run":
        return (str(ROOT / "bin/command-center"), rest)
    # Built-in adapters (opencode, hermes, pi, codex, btop, abtop, lazygit, yazi, amp, newsboat, lazydocker)
    if base in BUILTINS:
        if base == "btop" and "--compact" in rest:
            return (str(ROOT / "bin/cc-panel"), ["btop", "--compact"])
        return (str(ROOT / "bin/cc-panel"), [base])
    # Registered user apps in apps.json
    if app_registry is not None:
        try:
            saved_apps = app_registry.settings().get("apps", {})
            if base in saved_apps:
                return (str(ROOT / "bin/command-center"), ["run", base])
        except ValueError:
            pass
    # Known local monitoring tools (nvtop, htop, glances, nvitop, etc.)
    if base in LOCAL_MONITOR_TOOLS:
        return (cmd, [])
    return None


def classify_pane(command, args, host_registry=None, app_registry=None, shell_foreground=None):
    """Normalize a leaf pane's command/args and classify its startup mode.

    Returns dict:
        command: normalized executable path or None (plain shell)
        args: normalized argument list
        mode: 'auto_start' | 'suspended' | 'shell'
        kind: 'starter' | 'shell' | 'remote' | 'monitor' | 'tool'
        label: human-readable short description
    """
    cmd, argv = _unwrap_env(command, args)
    base = Path(cmd).name.casefold() if cmd else ""

    # Plain shell pane — check if a recognized app/agent/monitor was typed inside it
    is_shell = (not cmd) or (base in SHELL_NAMES) or (base == "cc-panel" and argv[:1] == ["shell"])
    if is_shell:
        recognized = _recognize_shell_foreground(shell_foreground, app_registry=app_registry, host_registry=host_registry)
        if recognized:
            cmd, argv = recognized
            base = Path(cmd).name.casefold()
        else:
            return dict(
                command=str(ROOT / "bin/cc-shell"),
                args=[],
                mode="shell",
                kind="shell",
                label="shell",
            )

    # Starter app picker pane
    if base == "cc-panel" and argv[:1] == ["apps"]:
        return dict(
            command=str(ROOT / "bin/cc-panel"),
            args=["apps"],
            mode="suspended",
            kind="starter",
            label="app picker",
        )

    # Remote SSH pane (`bin/cc-remote ... HOST [TOOL]`)
    if base == "cc-remote":
        # Extract positional host and optional tool, ignoring flags
        positionals = []
        skip_next = False
        for tok in argv:
            if skip_next:
                skip_next = False
                continue
            if tok == "--":
                break
            if tok in ("--title", "--retry-seconds"):
                skip_next = True
                continue
            if tok.startswith("-"):
                continue
            positionals.append(tok)
        rhost = positionals[0] if positionals else ""
        rtool = positionals[1] if len(positionals) >= 2 else None
        auto_start = False
        label = f"remote {rhost}" + (f": {rtool}" if rtool else ": shell")
        if rhost and host_registry is not None:
            try:
                host_rec, tool_rec = host_registry.resolve_remote(rhost, rtool)
                if tool_rec is not None:
                    auto_start = bool(tool_rec.get("auto_start", False))
                    label = f"{host_rec['id']}: {tool_rec['name']}"
                else:
                    label = f"{host_rec['id']}: shell"
            except ValueError:
                auto_start = bool(rtool and rtool.casefold() in DEFAULT_AUTO_START_TOOLS)
        elif rtool:
            auto_start = rtool.casefold() in DEFAULT_AUTO_START_TOOLS
        return dict(
            command=str(ROOT / "bin/cc-remote"),
            args=argv,
            mode="auto_start" if auto_start else "suspended",
            kind="remote",
            label=label,
        )

    # Unified multi-server overview pane (`bin/cc-overview`)
    if base == "cc-overview":
        return dict(
            command=str(ROOT / "bin/cc-overview"),
            args=argv,
            mode="auto_start",
            kind="monitor",
            label="server overview",
        )

    # Configured cc-panel tool (`bin/cc-panel <tool> ...`)
    if base == "cc-panel" and argv:
        tool = argv[0].casefold()
        if tool in LOCAL_MONITOR_TOOLS:
            return dict(
                command=str(ROOT / "bin/cc-panel"),
                args=argv,
                mode="auto_start",
                kind="monitor",
                label=tool + (" (compact)" if "--compact" in argv else ""),
            )
        return dict(
            command=str(ROOT / "bin/cc-panel"),
            args=argv,
            mode="suspended",
            kind="tool",
            label=tool,
        )

    # Omit transient floating command-center menus if captured while saving from the menu
    if base in ("command-center", "ccenter") and len(argv) >= 2 and argv[0] in ("apps", "hosts", "profile", "profiles", "cheatsheet", "keys", "cheat") and "--inline" in argv:
        return dict(command=None, args=[], mode="omit", kind="transient", label="menu")

    # `command-center run <tool> ...`
    if base in ("command-center", "ccenter") and len(argv) >= 2 and argv[0] == "run":
        tool = argv[1].casefold()
        if tool == "shell":
            return dict(
                command=str(ROOT / "bin/cc-shell"),
                args=[],
                mode="shell",
                kind="shell",
                label="shell",
            )
        is_mon = tool in LOCAL_MONITOR_TOOLS
        return dict(
            command=str(ROOT / "bin/command-center"),
            args=argv,
            mode="auto_start" if is_mon else "suspended",
            kind="monitor" if is_mon else "tool",
            label=tool,
        )

    # Direct executable (e.g. `/usr/bin/nvtop`, `/opt/homebrew/bin/opencode`)
    is_mon = base in LOCAL_MONITOR_TOOLS
    return dict(
        command=cmd,
        args=argv,
        mode="auto_start" if is_mon else "suspended",
        kind="monitor" if is_mon else "tool",
        label=base or "command",
    )


def _scan_kdl_leaf_panes(layout_text):
    """Locate every leaf terminal pane in a KDL layout along with its tab metadata and byte span."""
    panes = []
    # Find swap layout blocks to skip them (they describe arrangement slots, not live panes).
    skip_spans = []
    pos = 0
    n = len(layout_text)
    while pos < n:
        sm = re.search(r'(?m)^[ \t]*swap_(?:tiled|floating)_layout\b[^\n{]*\{', layout_text[pos:])
        if not sm:
            break
        open_b = pos + sm.end() - 1
        close_b = _find_matching_brace(layout_text, open_b)
        if close_b == -1:
            break
        skip_spans.append((pos + sm.start(), close_b + 1))
        pos = close_b + 1

    def is_skipped(offset):
        return any(s <= offset < e for s, e in skip_spans)

    # Find tab blocks first so each leaf pane knows its tab name and index.
    tab_spans = []
    pos = 0
    tab_index = 0
    while pos < n:
        match = re.search(r'(?m)^([ \t]*)tab\b([^\n{]*)\{', layout_text[pos:])
        if not match:
            break
        start = pos + match.start()
        open_brace = pos + match.end() - 1
        close_brace = _find_matching_brace(layout_text, open_brace)
        if close_brace == -1:
            break
        if not is_skipped(start):
            props = _parse_kdl_tokens(match.group(2))
            tab_name = next((tok[2] for tok in props if tok[0] == 'prop' and tok[1] == 'name'), f"Tab {tab_index + 1}")
            tab_spans.append((tab_index, tab_name, start, close_brace + 1))
            tab_index += 1
        pos = close_brace + 1

    def tab_for(offset):
        for idx, tname, tstart, tend in tab_spans:
            if tstart <= offset < tend:
                return idx, tname
        return 0, "Workspace"

    # Scan for every `pane` statement (either `pane ... { ... }` or single-line `pane ...`)
    pos = 0
    while pos < n:
        match = re.search(r'(?m)^([ \t]*)pane\b([^\n]*)', layout_text[pos:])
        if not match:
            break
        line_start = pos + match.start()
        indent = match.group(1)
        rest = match.group(2)
        line_end = pos + match.end()
        if is_skipped(line_start):
            pos = line_end
            continue

        # Check whether this pane opens a `{ ... }` block on the same line
        brace_in_rest = None
        i = 0
        while i < len(rest):
            ch = rest[i]
            if ch == '"':
                _, i = _read_kdl_string(rest, i)
                continue
            if ch == "/" and i + 1 < len(rest) and rest[i + 1] == "/":
                break
            if ch == "{":
                brace_in_rest = i
                break
            i += 1

        if brace_in_rest is not None:
            open_brace = line_start + len(indent) + 4 + brace_in_rest
            close_brace = _find_matching_brace(layout_text, open_brace)
            if close_brace == -1:
                pos = line_end
                continue
            header_part = rest[:brace_in_rest]
            body = layout_text[open_brace + 1:close_brace]
            masked = _strip_comments_and_strings(body)
            # Skip container panes (have child `pane`) and plugin panes (have `plugin`)
            if re.search(r'\b(?:pane|plugin|children)\b', masked):
                pos = open_brace + 1
                continue
            end_offset = close_brace + 1
            args = _extract_args_from_body(body)
            extra_lines = _extract_non_args_body_lines(body)
        else:
            header_part = rest
            end_offset = line_end
            args = []
            extra_lines = []

        tokens = _parse_kdl_tokens(header_part)
        props = [tok for tok in tokens if tok[0] == 'prop']
        command = next((tok[2] for tok in props if tok[1] == 'command'), None)
        cwd = next((tok[2] for tok in props if tok[1] == 'cwd'), None)
        tidx, tname = tab_for(line_start)
        panes.append(dict(
            start=line_start,
            end=end_offset,
            indent=indent,
            tab_index=tidx,
            tab_name=tname,
            props=props,
            command=command,
            cwd=cwd,
            args=args,
            extra_lines=extra_lines,
        ))
        pos = end_offset
    return panes


def _render_leaf_pane(pane, classified):
    """Render a normalized leaf pane back into valid KDL."""
    indent = pane["indent"]
    parts = ["pane"]
    for _, key, val, was_quoted in pane["props"]:
        if key in ("command", "start_suspended"):
            continue
        parts.append(f"{key}={kdl_string(val)}" if was_quoted else f"{key}={val}")
    if classified["command"]:
        parts.append("command=" + kdl_string(classified["command"]))
    if classified["mode"] == "suspended":
        parts.append("start_suspended=true")
    header = indent + " ".join(parts)
    body_lines = []
    if classified["args"]:
        body_lines.append(indent + "    args " + " ".join(kdl_string(arg) for arg in classified["args"]))
    body_lines.extend(pane["extra_lines"])
    if not body_lines:
        return header
    return header + " {\n" + "\n".join(body_lines) + "\n" + indent + "}"


def _match_shell_foregrounds(scanned_panes, live_panes):
    """Pair live `list-panes --json` shell commands to shell leaf panes in matching tabs."""
    if not live_panes or not isinstance(live_panes, list):
        return {}
    # Group non-plugin live panes by tab_position (fallback tab_id)
    by_tab = {}
    for item in live_panes:
        if not isinstance(item, dict) or item.get("is_plugin") or item.get("exited"):
            continue
        tab_key = item.get("tab_position")
        if tab_key is None:
            tab_key = item.get("tab_id", 0)
        by_tab.setdefault(tab_key, []).append(item)

    matched = {}
    used = set()
    for idx, pane in enumerate(scanned_panes):
        cmd, argv = _unwrap_env(pane["command"], pane["args"])
        base = Path(cmd).name.casefold() if cmd else ""
        is_shell = (not cmd) or (base in SHELL_NAMES) or (base == "cc-panel" and argv[:1] == ["shell"])
        if not is_shell:
            continue
        candidates = by_tab.get(pane["tab_index"], [])
        # Prefer exact cwd match among unused live panes in this tab
        chosen = None
        for cidx, cand in enumerate(candidates):
            key = (pane["tab_index"], cidx)
            if key in used:
                continue
            if pane["cwd"] and cand.get("pane_cwd") == pane["cwd"]:
                chosen = (key, cand)
                break
        if chosen is None:
            for cidx, cand in enumerate(candidates):
                key = (pane["tab_index"], cidx)
                if key not in used:
                    chosen = (key, cand)
                    break
        if chosen is not None:
            used.add(chosen[0])
            matched[idx] = chosen[1].get("terminal_command")
    return matched


def normalize_layout(layout_text, live_panes=None, host_registry=None, app_registry=None, reviewer=None):
    """Normalize a Zellij `dump-layout` KDL string into a smart profile layout.

    Returns (normalized_kdl, pane_summary_list).
    """
    if "layout" not in layout_text:
        raise ValueError("Zellij did not return a valid layout")
    scanned = _scan_kdl_leaf_panes(layout_text)
    foregrounds = _match_shell_foregrounds(scanned, live_panes)
    classified_list = []
    for idx, pane in enumerate(scanned):
        info = classify_pane(
            pane["command"],
            pane["args"],
            host_registry=host_registry,
            app_registry=app_registry,
            shell_foreground=foregrounds.get(idx),
        )
        info["tab"] = pane["tab_name"]
        info["cwd"] = pane["cwd"] or ""
        classified_list.append(info)

    if reviewer is not None and classified_list:
        keep_only = [item for item in classified_list if item["mode"] != "omit"]
        reviewed = reviewer(keep_only)
        it = iter(reviewed)
        classified_list = [item if item["mode"] == "omit" else next(it) for item in classified_list]

    # Rebuild layout from back to front so byte offsets stay exact
    output = layout_text
    for pane, info in reversed(list(zip(scanned, classified_list))):
        replacement = "" if info["mode"] == "omit" else _render_leaf_pane(pane, info)
        output = output[:pane["start"]] + replacement + output[pane["end"]:]
    output = re.sub(r'(?m)^[ \t]*floating_panes\s*\{\s*\}\s*\n?', '', output)
    kept_summary = [item for item in classified_list if item["mode"] != "omit"]
    return output, kept_summary


def inspect_layout_panes(layout_text, host_registry=None, app_registry=None):
    """Inspect an already-saved profile KDL and report each pane's startup mode."""
    scanned = _scan_kdl_leaf_panes(layout_text)
    summary = []
    for pane in scanned:
        info = classify_pane(pane["command"], pane["args"], host_registry=host_registry, app_registry=app_registry)
        has_suspended = any(tok[1] == "start_suspended" and tok[2] == "true" for tok in pane["props"])
        if info["kind"] == "shell":
            mode = "shell"
        else:
            mode = "suspended" if has_suspended else "auto_start"
        summary.append(dict(tab=pane["tab_name"], label=info["label"], mode=mode, cwd=pane["cwd"] or ""))
    return summary


class ProfileRegistry:
    def __init__(self, config_dir=None, data_dir=None, environ=None):
        config, data, _ = paths()
        self.file = Path(config_dir or config) / "profiles.json"
        self.dir = Path(data_dir or data) / "profiles"
        self.backups_dir = self.dir / "backups"
        self.env = dict(tool_env() if environ is None else environ)

    def settings(self):
        if self.file.is_symlink():
            raise ValueError("Refusing to read a symlinked profile registry: " + str(self.file))
        try:
            if self.file.stat().st_size > 1024 * 1024:
                raise ValueError("profile registry exceeds 1 MiB")
            data = json.loads(self.file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("schema") != 1:
                raise ValueError("unsupported profile registry schema")
            if not isinstance(data.get("profiles"), dict):
                raise ValueError("invalid profiles field")
            default = data.get("default")
            if default is not None and (not isinstance(default, str) or valid_name(default) != default):
                raise ValueError("invalid default profile name")
            for key, meta in data["profiles"].items():
                if valid_name(key) != key or not isinstance(meta, dict):
                    raise ValueError("invalid profile entry: " + str(key))
                theme = meta.get("theme", "command-center")
                if theme not in THEMES:
                    raise ValueError("invalid theme for profile: " + key)
            return data
        except FileNotFoundError:
            return dict(schema=1, default=None, profiles={})
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ValueError("Cannot read " + str(self.file) + ": " + str(error)) from error

    def _update(self, change):
        if self.file.is_symlink():
            raise ValueError("Refusing to replace a symlinked profile registry: " + str(self.file))
        self.file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(str(self.file) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            data = self.settings()
            change(data)
            payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            if len(payload.encode("utf-8")) > 1024 * 1024:
                raise ValueError("Profile registry exceeds 1 MiB; existing settings were retained")
            with tempfile.NamedTemporaryFile(mode="w", dir=self.file.parent, delete=False, encoding="utf-8") as output:
                temporary = Path(output.name)
                output.write(payload)
            try:
                temporary.chmod(0o600)
                temporary.replace(self.file)
            finally:
                temporary.unlink(missing_ok=True)

    def layout_path(self, name):
        key = valid_name(name)
        return self.dir / (key + ".kdl")

    def _backup_existing(self, name):
        target = self.layout_path(name)
        if not target.is_file():
            return None
        self.backups_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = self.backups_dir / f"{name}-{stamp}-{os.getpid()}.kdl"
        counter = 0
        while backup.exists():
            counter += 1
            backup = self.backups_dir / f"{name}-{stamp}-{os.getpid()}-{counter}.kdl"
        content = target.read_bytes()
        with backup.open("xb") as handle:
            handle.write(content)
        backup.chmod(0o600)
        return backup

    def profiles(self):
        data = self.settings()
        default = data.get("default")
        items = []
        for key, meta in sorted(data["profiles"].items(), key=lambda pair: pair[0].casefold()):
            path = self.layout_path(key)
            items.append(dict(
                meta,
                name=key,
                is_default=(key == default),
                path=str(path),
                available=path.is_file(),
            ))
        return items

    def default_profile(self):
        data = self.settings()
        default = data.get("default")
        if not default:
            return None
        if default not in data["profiles"] or not self.layout_path(default).is_file():
            return None
        return self.get(default)

    def get(self, name):
        key = valid_name(name)
        data = self.settings()
        meta = data["profiles"].get(key)
        path = self.layout_path(key)
        if not meta or not path.is_file():
            raise ValueError("Unknown profile: " + key + ". Save one inside Zellij with: command-center profile save " + key)
        return dict(meta, name=key, is_default=(data.get("default") == key), path=str(path), available=True)

    def read_layout(self, name):
        record = self.get(name)
        target = Path(record["path"])
        if target.is_symlink():
            raise ValueError("Refusing to read a symlinked profile layout: " + str(target))
        return ensure_swap_layouts(target.read_text(encoding="utf-8"))

    def save(self, name, layout_text, theme="command-center", update=False, make_default=False,
             live_panes=None, host_registry=None, app_registry=None, reviewer=None):
        key = valid_name(name)
        if theme not in THEMES:
            raise ValueError("Unknown theme: " + str(theme))
        target = self.layout_path(key)
        if target.is_symlink():
            raise ValueError("Refusing to overwrite a symlinked profile layout: " + str(target))
        exists = target.exists() or key in self.settings()["profiles"]
        if exists and not update:
            raise ValueError(
                f"Profile '{key}' already exists. Pass --update to replace it (a timestamped backup will be saved first)."
            )
        normalized, summary = normalize_layout(
            layout_text,
            live_panes=live_panes,
            host_registry=host_registry,
            app_registry=app_registry,
            reviewer=reviewer,
        )
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = self._backup_existing(key) if exists else None
        with tempfile.NamedTemporaryFile(mode="w", dir=self.dir, delete=False, encoding="utf-8") as handle:
            temporary = Path(handle.name)
            handle.write(normalized)
        try:
            temporary.chmod(0o600)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)

        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        meta = dict(
            theme=theme,
            updated_at=now,
            auto_start_count=sum(1 for p in summary if p["mode"] == "auto_start"),
            suspended_count=sum(1 for p in summary if p["mode"] == "suspended"),
            shell_count=sum(1 for p in summary if p["mode"] == "shell"),
        )

        def change(data):
            data["profiles"][key] = meta
            if make_default:
                data["default"] = key

        self._update(change)
        return dict(
            name=key,
            path=str(target),
            backup=str(backup) if backup else None,
            theme=theme,
            panes=summary,
            is_default=(self.settings().get("default") == key),
        )

    def set_default(self, name):
        if name is None:
            self._update(lambda data: data.update(default=None))
            return None
        key = valid_name(name)
        self.get(key)
        self._update(lambda data: data.update(default=key))
        return key

    def delete(self, name):
        key = valid_name(name)
        self.get(key)
        backup = self._backup_existing(key)
        self.layout_path(key).unlink(missing_ok=True)

        def change(data):
            data["profiles"].pop(key, None)
            if data.get("default") == key:
                data["default"] = None

        self._update(change)
        return str(backup) if backup else None

    def backups(self, name=None):
        if not self.backups_dir.is_dir():
            return []
        pattern = (valid_name(name) + "-*.kdl") if name else "*.kdl"
        return sorted(self.backups_dir.glob(pattern), reverse=True)


def parse_sessions(output):
    """Parse `zellij list-sessions --no-formatting` output into {name: {'exited': bool}}."""
    sessions = {}
    for line in (output or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        name = stripped.split()[0]
        sessions[name] = {"exited": "(EXITED" in stripped}
    return sessions
