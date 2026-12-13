"""Searchable command & shortcut cheatsheet backed by config/cheatsheet.json."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from cc import ROOT, paths, sanitize, tool_env
from cc_catalogs import choose, clean

BUILTIN_TEMPLATE = ROOT / "config/cheatsheet.json"
USER_TEMPLATE_NAME = "cheatsheet.json"

# Only safe, interactive built-in command-center subcommands may be launched from Enter.
ALLOWED_RUN_COMMANDS = {
    ("apps", "--inline"),
    ("store",),
    ("overview",),
    ("profile", "--inline"),
    ("hosts", "--inline"),
}

USER_STARTER_TEMPLATE = {
    "version": 1,
    "description": "Personal Command Center cheatsheet entries. Entries here appear at the top of 'ccenter keys' / 'Ctrl+g, ?'.",
    "entries": [
        {
            "category": "Custom",
            "key": "ccenter remote llm nvtop --tiled",
            "summary": "Example personal command — edit ~/.config/command-center/cheatsheet.json",
            "details": "Add your own frequently used commands or reminders in this file. Remove this example entry whenever you like.",
        }
    ],
}


def user_template_path(config_dir=None):
    base = Path(config_dir) if config_dir is not None else paths()[0]
    return base / USER_TEMPLATE_NAME


def _normalize_entries(raw, allow_run=False, default_category="General"):
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        raise ValueError("Cheatsheet template must be a JSON object with an 'entries' list")
    normalized = []
    for item in raw["entries"]:
        if not isinstance(item, dict):
            continue
        key = clean(item.get("key", ""), 120)
        summary = clean(item.get("summary", ""), 240)
        if not key or not summary:
            continue
        category = clean(item.get("category") or default_category, 80) or default_category
        details = clean(item.get("details", ""), 800)
        entry = {
            "category": category,
            "key": key,
            "summary": summary,
            "details": details,
        }
        if allow_run and isinstance(item.get("run"), list):
            candidate = tuple(str(part) for part in item["run"])
            if candidate in ALLOWED_RUN_COMMANDS:
                entry["run"] = list(candidate)
        normalized.append(entry)
    return normalized


def _load_json_file(path):
    if path.is_symlink():
        raise ValueError(f"Refusing symlinked cheatsheet file: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error
    return data


def load_entries(config_dir=None, include_user=True):
    """Load built-in cheatsheet entries and prepend any valid personal entries."""
    builtin_entries = _normalize_entries(_load_json_file(BUILTIN_TEMPLATE), allow_run=True)
    user_entries = []
    if include_user:
        custom_path = user_template_path(config_dir)
        if custom_path.exists() or custom_path.is_symlink():
            user_entries = _normalize_entries(
                _load_json_file(custom_path),
                allow_run=False,
                default_category="Custom",
            )
    return user_entries + builtin_entries


def init_user_template(config_dir=None):
    """Create a starter personal cheatsheet template without overwriting an existing one."""
    target = user_template_path(config_dir)
    if target.is_symlink():
        raise ValueError(f"Refusing symlinked cheatsheet file: {target}")
    if target.exists():
        return target, False
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(USER_STARTER_TEMPLATE, indent=2) + "\n"
    with target.open("x", encoding="utf-8") as handle:
        handle.write(payload)
    target.chmod(0o600)
    return target, True


def filter_entries(entries, query=""):
    tokens = [tok.lower() for tok in clean(query, 200).split() if tok]
    if not tokens:
        return list(entries)
    matched = []
    for entry in entries:
        haystack = " ".join((
            entry["category"],
            entry["key"],
            entry["summary"],
            entry.get("details", ""),
        )).lower()
        if all(tok in haystack for tok in tokens):
            matched.append(entry)
    return matched


def format_plain(entries, query="", use_color=False):
    """Render a clean, grouped reference card for terminal output."""
    filtered = filter_entries(entries, query)
    if not filtered:
        return f"No cheatsheet entries match: {clean(query, 120)}"

    bold = "\033[1m" if use_color else ""
    cyan = "\033[36m" if use_color else ""
    yellow = "\033[33m" if use_color else ""
    dim = "\033[2m" if use_color else ""
    reset = "\033[0m" if use_color else ""

    grouped = {}
    order = []
    for entry in filtered:
        cat = entry["category"]
        if cat not in grouped:
            grouped[cat] = []
            order.append(cat)
        grouped[cat].append(entry)

    key_width = min(32, max(len(e["key"]) for e in filtered) + 2)
    lines = [
        f"{bold}Command Center Cheatsheet{reset}  {dim}(Popup anytime: Ctrl+g, ?){reset}",
        f"{dim}Remember: Ctrl+g unlocks Zellij controls; most actions return to Locked mode automatically.{reset}",
    ]
    for cat in order:
        lines.append("")
        lines.append(f"{bold}{cyan}── {sanitize(cat)} ──{reset}")
        for entry in grouped[cat]:
            key_text = sanitize(entry["key"]).ljust(key_width)
            lines.append(f"  {yellow}{key_text}{reset}{sanitize(entry['summary'])}")
    lines.append("")
    lines.append(f"{dim}Customize: ccenter keys --init-template   |   Search: ccenter keys --plain --query tab{reset}")
    return "\n".join(lines)


def cheatsheet_menu(query="", config_dir=None):
    """Open an interactive searchable fzf cheatsheet popup."""
    entries = load_entries(config_dir=config_dir)
    if not shutil.which("fzf", path=tool_env()["PATH"]):
        print(format_plain(entries, query=query, use_color=sys.stdout.isatty()))
        if sys.stdin.isatty():
            try:
                input("\nPress Enter to close...")
            except EOFError:
                pass
        return 0

    rows = []
    for entry in entries:
        run_argv = entry.get("run")
        action_hint = "  [Enter: launch]" if run_argv else ""
        description = entry["summary"] + action_hint
        if entry.get("details"):
            description += " — " + entry["details"]
        rows.append({
            "name": entry["key"],
            "description": description,
            "category": entry["category"],
            "url": "",
            "formula": "",
            "run": run_argv,
        })

    header = (
        "Type to filter (e.g. tab, split, detach, remote, profile)  ·  "
        "Ctrl+P toggle details  ·  Enter launch menu item / close  ·  Esc close"
    )
    selected = choose(rows, "Cheatsheet", header=header, query=query, preview=True)
    if not selected:
        return 0

    run_argv = selected.get("run")
    if isinstance(run_argv, list) and tuple(run_argv) in ALLOWED_RUN_COMMANDS:
        launcher = str(ROOT / "bin/command-center")
        os.execve(launcher, ["command-center", *run_argv], tool_env())
    return 0
