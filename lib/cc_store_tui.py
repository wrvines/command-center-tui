"""Rich visual Textual App Store TUI backed by apps.json, catalogs, hosts.json, and managed app folders."""
import base64
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from cc import ROOT, sanitize, tool_env
from cc_apps import CATEGORIES, PANEL_TOOLS, Registry, app_id
from cc_catalogs import SOURCES, clean, configured_app, load_catalog, open_url
from cc_hosts import HostRegistry
from cc_overview_tui import has_textual, setup_tui_venv, venv_python
from cc_store import (
    clone_github_repo,
    fetch_github_release,
    install_github_release,
    managed_app_dir,
    parse_github_repo,
    remove_managed_app_dir,
    select_release_assets,
)

STORE_TABS = (
    ("installed", "★ Installed"),
    ("awesome-tuis", "Awesome TUIs"),
    ("awesome-cli", "Awesome CLI"),
    ("homebrew", "Homebrew"),
    ("remotes", "Remote Servers"),
)


def build_installed_items(app_registry=None, host_registry=None):
    """Build normalized display rows for the Installed & Favorites tab."""
    reg = app_registry or Registry()
    hreg = host_registry or HostRegistry()
    apps = reg.applications()
    favs = set(reg.favorites())
    items = []

    # Pinned remote tools first among favorites, alongside pinned local apps
    for app in apps:
        if app.get("favorite"):
            items.append(dict(
                kind="local",
                id=app["tool"],
                name=app["name"],
                category=app.get("category_name", "Utilities"),
                favorite=True,
                installed=bool(app.get("available")),
                description=app.get("description", ""),
                argv=app.get("argv", []),
                managed_dir=app.get("managed_dir"),
                source=app.get("source"),
                builtin=bool(app.get("builtin")),
            ))

    for fav in reg.favorites():
        if not fav.startswith("remote:"):
            continue
        _, rhost, rtool = fav.split(":", 2)
        try:
            hrec, trec = hreg.resolve_remote(rhost, None if rtool == "shell" else rtool)
        except ValueError:
            continue
        tlabel = trec["name"] if trec else "Shell"
        items.append(dict(
            kind="remote",
            id=fav,
            host=hrec["id"],
            tool=None if rtool == "shell" else trec["id"],
            name=f"{hrec['id']}: {tlabel}",
            category="Remote Servers",
            favorite=True,
            installed=True,
            description=f"SSH · {hrec['target']}" + (" · auto-start" if trec and trec.get("auto_start") else ""),
            target=hrec["target"],
            auto_start=bool(trec and trec.get("auto_start")),
        ))

    for app in apps:
        if not app.get("favorite"):
            items.append(dict(
                kind="local",
                id=app["tool"],
                name=app["name"],
                category=app.get("category_name", "Utilities"),
                favorite=False,
                installed=bool(app.get("available")),
                description=app.get("description", ""),
                argv=app.get("argv", []),
                managed_dir=app.get("managed_dir"),
                source=app.get("source"),
                builtin=bool(app.get("builtin")),
            ))
    return items


def build_remote_items(app_registry=None, host_registry=None):
    """Build normalized display rows for the Remote Servers tab."""
    reg = app_registry or Registry()
    hreg = host_registry or HostRegistry()
    favs = set(reg.favorites())
    items = []
    for hrec in hreg.hosts():
        for tkey, trec in sorted(hrec.get("tools", {}).items(), key=lambda pair: pair[1]["name"].casefold()):
            fav_key = f"remote:{hrec['id']}:{tkey}"
            items.append(dict(
                kind="remote",
                id=fav_key,
                host=hrec["id"],
                tool=tkey,
                name=f"{hrec['id']}: {trec['name']}",
                category=hrec.get("role") or "Remote",
                favorite=fav_key in favs,
                installed=True,
                description=f"{hrec['target']} · {shlex.join(trec['argv'])}",
                target=hrec["target"],
                auto_start=bool(trec.get("auto_start")),
            ))
        shell_fav = f"remote:{hrec['id']}:shell"
        items.append(dict(
            kind="remote",
            id=shell_fav,
            host=hrec["id"],
            tool=None,
            name=f"{hrec['id']}: Shell",
            category=hrec.get("role") or "Remote",
            favorite=shell_fav in favs,
            installed=True,
            description=f"{hrec['target']} · Interactive SSH shell",
            target=hrec["target"],
            auto_start=False,
        ))
    return items


def filter_store_items(items, query):
    """Fast case-insensitive multi-token filter across name, category, and description."""
    tokens = [tok for tok in (query or "").casefold().split() if tok]
    if not tokens:
        return items
    matched = []
    for item in items:
        haystack = " ".join((
            str(item.get("name", "")),
            str(item.get("category", "")),
            str(item.get("description", "")),
            "favorite" if item.get("favorite") else "",
        )).casefold()
        if all(tok in haystack for tok in tokens):
            matched.append(item)
    return matched


def format_item_detail(item, release_info=None, extra_log=""):
    """Format an item's detail panel markup safely (Rich markup escaped for untrusted text)."""
    def esc(val):
        return clean(val, 2000).replace("[", r"\[")

    lines = []
    star = "[#ffff00]★[/#ffff00] " if item.get("favorite") else ""
    lines.append(f"{star}[bold #00aaff]{esc(item.get('name', ''))}[/bold #00aaff]")
    badges = []
    if item.get("category"):
        badges.append(f"[#00ffcc]{esc(item['category'])}[/#00ffcc]")
    if item.get("kind") == "remote":
        badges.append("[#00ff00]REMOTE SSH[/#00ff00]")
        if item.get("auto_start"):
            badges.append("[#ffff00]AUTO-START[/#ffff00]")
    elif item.get("installed"):
        badges.append("[#00ff00]INSTALLED[/#00ff00]")
    elif item.get("kind") == "catalog":
        badges.append("[#666666]CATALOG[/#666666]")
    if badges:
        lines.append("  ".join(badges))
    lines.append("")

    if item.get("description"):
        lines.append(esc(item["description"]))
        lines.append("")

    if item.get("kind") == "local":
        if item.get("argv"):
            lines.append(f"[#666666]Command:[/#666666] {esc(shlex.join(item['argv']))}")
        if item.get("managed_dir"):
            folder = managed_app_dir(item["managed_dir"])
            lines.append(f"[#666666]Managed folder:[/#666666] {esc(str(folder))}")
        if isinstance(item.get("source"), dict):
            src = item["source"]
            tag = f" ({src['tag']})" if src.get("tag") else ""
            lines.append(f"[#666666]Source:[/#666666] {esc(src.get('kind', ''))} · {esc(src.get('repo', ''))}{esc(tag)}")
    elif item.get("kind") == "remote":
        lines.append(f"[#666666]Host:[/#666666] {esc(item.get('host', ''))} ({esc(item.get('target', ''))})")
        lines.append(f"[#666666]Tool:[/#666666] {esc(item.get('tool') or 'Interactive SSH shell')}")
    elif item.get("kind") == "catalog":
        if item.get("url"):
            lines.append(f"[#666666]URL:[/#666666] [#00aaff]{esc(item['url'])}[/#00aaff]")
        gh = parse_github_repo(item.get("url", ""))
        if gh:
            lines.append(f"[#666666]GitHub:[/#666666] {esc(gh[0])}/{esc(gh[1])}")
            lines.append(f"[#666666]Install folder:[/#666666] ~/.local/share/command-center/apps/{esc(app_id(gh[1]) if gh[1] else 'app')}")
        if item.get("formula"):
            lines.append(f"[#666666]Homebrew:[/#666666] brew install --formula {esc(item['formula'])}")

    if release_info:
        lines.append("")
        lines.append(f"[bold #00ffcc]GitHub Release {esc(release_info.get('tag', ''))}[/bold #00ffcc]")
        matched = release_info.get("matched_assets") or []
        if matched:
            top = matched[0]
            lines.append(f"[#00ff00]● Matched binary:[/#00ff00] {esc(top['name'])} ({top['size'] // 1024} KiB)")
        else:
            lines.append("[#ffff00]No prebuilt binary matched this OS/arch — use Clone Repo (c) instead.[/#ffff00]")
        body = (release_info.get("body") or "").strip()
        if body:
            lines.append("")
            lines.append("[#666666]Release notes:[/#666666]")
            lines.append(esc(body[:600]))

    if extra_log:
        lines.append("")
        lines.append("[bold #00aaff]Activity[/bold #00aaff]")
        lines.append(esc(extra_log[:1200]))

    return "\n".join(lines)


def run_textual_store(initial_tab="installed", initial_query=""):
    """Launch the rich interactive Textual App Store TUI."""
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import ModalScreen
    from textual.widgets import Button, Footer, Header, Input, ListItem, ListView, Static, TabbedContent, TabPane

    class ConfirmModal(ModalScreen):
        CSS = """
        ConfirmModal {
            align: center middle;
            background: rgba(0, 0, 0, 0.75);
        }
        #modal-box {
            width: 72;
            max-width: 90%;
            height: auto;
            background: #0a0a0a;
            border: heavy #00ff00;
            padding: 1 2;
        }
        #modal-title {
            color: #00aaff;
            text-style: bold;
            margin-bottom: 1;
        }
        #modal-body {
            color: #cccccc;
            margin-bottom: 1;
        }
        #modal-actions {
            height: auto;
            align-horizontal: right;
        }
        #modal-actions Button {
            margin-left: 1;
        }
        """
        BINDINGS = [Binding("escape", "cancel", "Cancel")]

        def __init__(self, title, body, confirm_label="Confirm"):
            super().__init__()
            self._title = title
            self._body = body
            self._confirm_label = confirm_label

        def compose(self) -> ComposeResult:
            with Vertical(id="modal-box"):
                yield Static(self._title, id="modal-title")
                yield Static(self._body, id="modal-body")
                with Horizontal(id="modal-actions"):
                    yield Button("Cancel", id="cancel", variant="default")
                    yield Button(self._confirm_label, id="confirm", variant="success")

        def action_cancel(self):
            self.dismiss(False)

        def on_button_pressed(self, event: Button.Pressed):
            self.dismiss(event.button.id == "confirm")

    class HostFormModal(ModalScreen):
        CSS = """
        HostFormModal {
            align: center middle;
            background: rgba(0, 0, 0, 0.78);
        }
        #host-form-box {
            width: 76;
            max-width: 92%;
            height: auto;
            background: #0a0a0a;
            border: heavy #00ff00;
            padding: 1 2;
        }
        #host-form-title {
            color: #00aaff;
            text-style: bold;
            margin-bottom: 1;
        }
        .form-label {
            color: #00ffcc;
            margin-top: 1;
        }
        #host-form-error {
            color: #ff4444;
            margin-top: 1;
        }
        #host-form-actions {
            height: auto;
            align-horizontal: right;
            margin-top: 1;
        }
        #host-form-actions Button {
            margin-left: 1;
        }
        """
        BINDINGS = [Binding("escape", "cancel", "Cancel")]

        def __init__(self, existing=None):
            super().__init__()
            self.existing = existing

        def compose(self) -> ComposeResult:
            ex = self.existing or {}
            is_edit = bool(self.existing)
            title = f"Edit Remote Host: {ex.get('id', '')}" if is_edit else "Add Remote Host"
            default_tools = ",".join(sorted(ex.get("tools", {}).keys())) if is_edit else "nvtop,btop"
            with Vertical(id="host-form-box"):
                yield Static(title, id="host-form-title")
                yield Static("Short Host ID (e.g. llm, media, games):", classes="form-label")
                yield Input(value=ex.get("id", ""), placeholder="llm", id="hf-id", disabled=is_edit)
                yield Static("SSH Target (alias or user@ip, e.g. will@192.168.0.12):", classes="form-label")
                yield Input(value=ex.get("target", ""), placeholder="will@192.168.0.12", id="hf-target")
                yield Static("Display Name:", classes="form-label")
                yield Input(value=ex.get("name", ""), placeholder="LLM Inference", id="hf-name")
                yield Static("Role (llm, media, games, server):", classes="form-label")
                yield Input(value=ex.get("role", ""), placeholder="llm", id="hf-role")
                if not is_edit:
                    yield Static("Starter Tools (comma-separated):", classes="form-label")
                    yield Input(value=default_tools, placeholder="nvtop,btop", id="hf-tools")
                yield Static("", id="host-form-error")
                with Horizontal(id="host-form-actions"):
                    yield Button("Cancel", id="hf-cancel", variant="default")
                    yield Button("Save Host", id="hf-save", variant="success")

        def action_cancel(self):
            self.dismiss(None)

        def on_button_pressed(self, event: Button.Pressed):
            if event.button.id == "hf-cancel":
                self.dismiss(None)
                return
            if event.button.id == "hf-save":
                hid = self.query_one("#hf-id", Input).value.strip()
                target = self.query_one("#hf-target", Input).value.strip()
                name = self.query_one("#hf-name", Input).value.strip() or hid
                role = self.query_one("#hf-role", Input).value.strip()
                tools_list = None
                if not self.existing:
                    raw_tools = self.query_one("#hf-tools", Input).value.strip()
                    tools_list = [t.strip() for t in raw_tools.split(",") if t.strip()]
                try:
                    hreg = HostRegistry()
                    if self.existing:
                        hreg.add_host(
                            self.existing["id"], target, name=name, role=role,
                            description=self.existing.get("description", ""),
                            port=self.existing.get("port"), replace=True,
                        )
                        saved_id = self.existing["id"]
                    else:
                        saved_id = hreg.add_host(hid, target, name=name, role=role, tools=tools_list)
                    self.dismiss(saved_id)
                except ValueError as error:
                    self.query_one("#host-form-error", Static).update(str(error))

    class StoreRow(ListItem):
        def __init__(self, item):
            super().__init__()
            self.item = item

        def compose(self) -> ComposeResult:
            star = "[#ffff00]★[/#ffff00] " if self.item.get("favorite") else "  "
            inst = " [#00ff00][installed][/#00ff00]" if self.item.get("kind") == "catalog" and self.item.get("installed") else ""
            cat = clean(self.item.get("category", ""), 32).replace("[", r"\[")
            name = clean(self.item.get("name", ""), 60).replace("[", r"\[")
            desc = clean(self.item.get("description", ""), 70).replace("[", r"\[")
            yield Static(f"{star}[bold #cccccc]{name}[/bold #cccccc]{inst}  [#00ffcc]{cat}[/#00ffcc]\n    [#666666]{desc}[/#666666]")

    class CommandCenterStoreApp(App):
        TITLE = "Command Center · Visual App Store"
        CSS = """
        Screen {
            background: #050505;
            color: #cccccc;
        }
        #search-bar {
            height: 3;
            padding: 0 1;
            background: #0a0a0a;
        }
        #search-input {
            background: #111111;
            border: round #333333;
            color: #cccccc;
        }
        #search-input:focus {
            border: round #00ff00;
        }
        #main-split {
            height: 1fr;
            padding: 0 1;
        }
        #left-pane {
            width: 56%;
            border: round #333333;
            background: #080808;
        }
        #right-pane {
            width: 44%;
            border: round #333333;
            background: #0a0a0a;
            padding: 1 2;
            margin-left: 1;
        }
        #action-bar {
            height: auto;
            dock: bottom;
            padding-top: 1;
        }
        #action-bar Button {
            margin-right: 1;
            margin-bottom: 1;
        }
        ListView > ListItem.--highlight {
            background: #182618;
        }
        #tab-status {
            height: 1;
            padding: 0 2;
            background: #111111;
            color: #00ffcc;
        }
        """
        BINDINGS = [
            Binding("/", "focus_search", "Search"),
            Binding("1", "switch_tab('installed')", "Installed", show=False),
            Binding("2", "switch_tab('awesome-tuis')", "Awesome TUIs", show=False),
            Binding("3", "switch_tab('awesome-cli')", "Awesome CLI", show=False),
            Binding("4", "switch_tab('homebrew')", "Homebrew", show=False),
            Binding("5", "switch_tab('remotes')", "Remotes", show=False),
            Binding("enter", "launch_tiled", "Launch"),
            Binding("f", "launch_floating", "Float"),
            Binding("p", "toggle_pin", "★ Pin"),
            Binding("g", "inspect_release", "Release"),
            Binding("i", "install_selected", "Install"),
            Binding("c", "clone_selected", "Clone"),
            Binding("a", "add_host", "+Host"),
            Binding("e", "edit_host", "Edit Host"),
            Binding("u", "uninstall_selected", "Uninstall"),
            Binding("o", "copy_url", "URL"),
            Binding("R", "refresh_tab", "Refresh"),
            Binding("shift+up", "scroll_detail_up", "Scroll ↑", show=False),
            Binding("shift+down", "scroll_detail_down", "Scroll ↓", show=False),
            Binding("ctrl+u", "scroll_detail_page_up", "Detail PgUp", show=False),
            Binding("ctrl+d", "scroll_detail_page_down", "Detail PgDn", show=False),
            Binding("escape", "back_or_quit", "Back/Quit", show=False),
            Binding("q", "quit", "Quit"),
        ]

        def __init__(self):
            super().__init__()
            self.active_tab = initial_tab if any(t[0] == initial_tab for t in STORE_TABS) else "installed"
            self.query_text = initial_query
            self.tab_cache = {}
            self.filtered_items = []
            self.selected_item = None
            self.release_cache = {}
            self.activity_log = ""

        def compose(self) -> ComposeResult:
            yield Header(show_clock=True)
            with TabbedContent(initial=self.active_tab, id="store-tabs"):
                for tab_id, label in STORE_TABS:
                    yield TabPane(label, id=tab_id)
            with Horizontal(id="search-bar"):
                yield Input(value=self.query_text, placeholder="Type to search apps, categories, or descriptions… (press / to focus)", id="search-input")
            yield Static("Ready", id="tab-status")
            with Horizontal(id="main-split"):
                yield ListView(id="left-pane")
                with Vertical(id="right-pane"):
                    with VerticalScroll(id="detail-scroll"):
                        yield Static("Select an item to view details and actions.", id="detail-body")
                    with Horizontal(id="action-bar"):
                        yield Button("Launch", id="btn-launch", variant="success")
                        yield Button("Float", id="btn-float", variant="default")
                        yield Button("★ Pin", id="btn-pin", variant="default")
                        yield Button("Install", id="btn-install", variant="primary")
                        yield Button("Clone", id="btn-clone", variant="default")
                        yield Button("+ Host", id="btn-add-host", variant="default")
                        yield Button("Edit Host", id="btn-edit-host", variant="default")
                        yield Button("Uninstall", id="btn-uninstall", variant="error")
            yield Footer()

        def on_mount(self):
            self._load_active_tab(refresh=False)
            self.query_one("#left-pane", ListView).focus()

        def action_scroll_detail_up(self):
            self.query_one("#detail-scroll", VerticalScroll).scroll_up(animate=False)

        def action_scroll_detail_down(self):
            self.query_one("#detail-scroll", VerticalScroll).scroll_down(animate=False)

        def action_scroll_detail_page_up(self):
            self.query_one("#detail-scroll", VerticalScroll).scroll_page_up(animate=False)

        def action_scroll_detail_page_down(self):
            self.query_one("#detail-scroll", VerticalScroll).scroll_page_down(animate=False)

        def action_back_or_quit(self):
            search = self.query_one("#search-input", Input)
            if self.focused is search:
                self.query_one("#left-pane", ListView).focus()
            else:
                self.exit()

        def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated):
            if event.pane and event.pane.id:
                self.active_tab = event.pane.id
                self.activity_log = ""
                self._load_active_tab(refresh=False)

        def action_switch_tab(self, tab_id):
            self.query_one("#store-tabs", TabbedContent).active = tab_id

        def action_focus_search(self):
            self.query_one("#search-input", Input).focus()

        def on_input_changed(self, event: Input.Changed):
            if event.input.id == "search-input":
                self.query_text = event.value
                self._render_list()

        def on_input_submitted(self, event: Input.Submitted):
            if event.input.id == "search-input":
                self.query_one("#left-pane", ListView).focus()

        def _set_status(self, text):
            self.query_one("#tab-status", Static).update(text)

        def _load_active_tab(self, refresh=False):
            tab = self.active_tab
            if tab == "installed":
                self.tab_cache[tab] = build_installed_items()
                self._set_status(f"★ Installed & Favorites ({len(self.tab_cache[tab])} items)")
                self._render_list()
                return
            if tab == "remotes":
                self.tab_cache[tab] = build_remote_items()
                self._set_status(f"Remote Servers ({len(self.tab_cache[tab])} remote tools/shells)")
                self._render_list()
                return
            if tab in self.tab_cache and not refresh:
                self._render_list()
                return
            self._set_status(f"Loading {SOURCES[tab]['name']}…")
            self.run_worker(lambda: self._fetch_catalog_tab(tab, refresh), exclusive=True, thread=True)

        def _fetch_catalog_tab(self, source, refresh):
            try:
                snap = load_catalog(source, refresh=refresh)
                reg = Registry()
                installed_keys = {a["tool"] for a in reg.applications(include_hidden=True) if a.get("available")}
                rows = []
                for entry in snap["entries"]:
                    tool = configured_app(entry) if entry["name"].casefold() in installed_keys else None
                    rows.append(dict(
                        kind="catalog",
                        source_name=source,
                        id=entry["name"].casefold(),
                        tool=tool,
                        installed=bool(tool),
                        favorite=False,
                        name=entry["name"],
                        category=entry.get("category", source),
                        description=entry.get("description", ""),
                        url=entry.get("url", ""),
                        formula=entry.get("formula", ""),
                    ))
                status = (f"{SOURCES[source]['name']} · {len(rows)} tools · {snap['coverage']}" +
                          (" · STALE CACHE" if snap.get("stale") else ""))
                self.call_from_thread(self._apply_catalog_tab, source, rows, status)
            except ValueError as error:
                self.call_from_thread(self._set_status, f"Error loading {source}: {clean(error, 200)}")

        def _apply_catalog_tab(self, source, rows, status):
            self.tab_cache[source] = rows
            if self.active_tab == source:
                self._set_status(status)
                self._render_list()

        def _render_list(self):
            items = self.tab_cache.get(self.active_tab, [])
            self.filtered_items = filter_store_items(items, self.query_text)[:250]
            lv = self.query_one("#left-pane", ListView)
            lv.clear()
            for item in self.filtered_items:
                lv.append(StoreRow(item))
            if self.filtered_items:
                self.selected_item = self.filtered_items[0]
                lv.index = 0
                self._render_detail()
            else:
                self.selected_item = None
                self.query_one("#detail-body", Static).update("No matching items.")

        def on_list_view_highlighted(self, event: ListView.Highlighted):
            if isinstance(event.item, StoreRow):
                self.selected_item = event.item.item
                self.activity_log = ""
                self._render_detail()

        def _render_detail(self):
            if not self.selected_item:
                return
            url = self.selected_item.get("url", "")
            rel = self.release_cache.get(url)
            self.query_one("#detail-body", Static).update(
                format_item_detail(self.selected_item, release_info=rel, extra_log=self.activity_log)
            )

        def on_button_pressed(self, event: Button.Pressed):
            mapping = {
                "btn-launch": self.action_launch_tiled,
                "btn-float": self.action_launch_floating,
                "btn-pin": self.action_toggle_pin,
                "btn-install": self.action_install_selected,
                "btn-clone": self.action_clone_selected,
                "btn-add-host": self.action_add_host,
                "btn-edit-host": self.action_edit_host,
                "btn-uninstall": self.action_uninstall_selected,
            }
            fn = mapping.get(event.button.id)
            if fn:
                fn()

        def _launch(self, floating=False):
            item = self.selected_item
            if not item:
                return
            if not os.environ.get("ZELLIJ"):
                self.notify("Open inside ccenter (Zellij) to launch tiles directly", severity="warning")
                return
            launcher = str(ROOT / "bin/command-center")
            if item["kind"] == "remote":
                cmd = [launcher, "remote", item["host"]]
                if item.get("tool"):
                    cmd.append(item["tool"])
                cmd.append("--floating" if floating else "--tiled")
            else:
                tool = item.get("tool") or (item["id"] if item["kind"] == "local" else None)
                if not tool or not item.get("installed"):
                    self.notify("Install this app first (press i)", severity="warning")
                    return
                cmd = [launcher, "pane", tool]
                if tool == "btop":
                    cmd.append("--compact")
                if floating:
                    cmd.append("--floating")
            try:
                subprocess.run(cmd, env=tool_env(), check=True)
                self.notify(f"Launched {item['name']}")
            except (OSError, subprocess.SubprocessError) as error:
                self.notify(f"Launch failed: {error}", severity="error")

        def action_launch_tiled(self):
            self._launch(floating=False)

        def action_launch_floating(self):
            self._launch(floating=True)

        def action_toggle_pin(self):
            item = self.selected_item
            if not item or item["kind"] not in ("local", "remote"):
                self.notify("Pin installed apps or remote tools from Installed / Remote tabs", severity="warning")
                return
            reg = Registry()
            key = item["id"]
            if item.get("favorite"):
                reg.unpin(key)
                self.notify(f"Unpinned {item['name']}")
            else:
                reg.pin(key)
                self.notify(f"Pinned ★ {item['name']}")
            self.tab_cache.pop("installed", None)
            self.tab_cache.pop("remotes", None)
            self._load_active_tab(refresh=False)

        def action_inspect_release(self):
            item = self.selected_item
            if not item or not item.get("url"):
                return
            gh = parse_github_repo(item["url"])
            if not gh:
                self.notify("Not a GitHub repository URL", severity="warning")
                return
            self.activity_log = f"Fetching latest GitHub release for {gh[0]}/{gh[1]}…"
            self._render_detail()
            self.run_worker(lambda: self._fetch_release_worker(item["url"], gh[0], gh[1]), exclusive=True, thread=True)

        def _fetch_release_worker(self, url, owner, repo):
            try:
                rel = fetch_github_release(owner, repo)
                rel["matched_assets"] = select_release_assets(rel["assets"])
                self.release_cache[url] = rel
                self.call_from_thread(self._set_activity, f"Loaded release {rel['tag']} ({len(rel['matched_assets'])} matching binary asset(s))")
            except ValueError as error:
                self.call_from_thread(self._set_activity, f"Release check failed: {error}")

        def _set_activity(self, text):
            self.activity_log = text
            self._render_detail()

        def action_install_selected(self):
            item = self.selected_item
            if not item or item["kind"] != "catalog":
                self.notify("Select a catalog entry to install", severity="warning")
                return
            if item.get("formula"):
                formula = item["formula"]
                def on_brew(ok):
                    if ok:
                        self._set_activity(f"Running brew install --formula {formula}…")
                        self.run_worker(lambda: self._install_brew_worker(formula), exclusive=True, thread=True)
                self.push_screen(
                    ConfirmModal("Install Homebrew Formula", f"Command:\n  brew install --formula {formula}", "Install"),
                    on_brew,
                )
                return
            gh = parse_github_repo(item.get("url", ""))
            if not gh:
                self.notify("No Homebrew formula or GitHub URL — press o to copy project URL", severity="warning")
                return
            owner, repo = gh
            rel = self.release_cache.get(item["url"])
            if not rel:
                self._set_activity(f"Checking GitHub releases for {owner}/{repo}…")
                self.run_worker(lambda: self._prepare_github_install(item, owner, repo), exclusive=True, thread=True)
            else:
                self._confirm_github_release(item, owner, repo, rel)

        def _prepare_github_install(self, item, owner, repo):
            try:
                rel = fetch_github_release(owner, repo)
                rel["matched_assets"] = select_release_assets(rel["assets"])
                self.release_cache[item["url"]] = rel
                self.call_from_thread(self._confirm_github_release, item, owner, repo, rel)
            except ValueError as error:
                self.call_from_thread(self._set_activity, f"GitHub release check failed: {error}")

        def _confirm_github_release(self, item, owner, repo, rel):
            matched = rel.get("matched_assets") or []
            if not matched:
                self._set_activity("No prebuilt binary matched this OS/arch. Press c to clone the repo instead.")
                return
            asset = matched[0]
            tool_key = re.sub(r"[^a-z0-9+_.@-]", "-", (item["name"] or repo).casefold()).strip("-._@+") or app_id(repo)
            dest = managed_app_dir(tool_key)
            def on_confirm(ok):
                if ok:
                    self._set_activity(f"Downloading {asset['name']} into {dest}…")
                    self.run_worker(
                        lambda: self._install_github_worker(owner, repo, asset, tool_key, item["name"], rel["tag"]),
                        exclusive=True, thread=True,
                    )
            self.push_screen(
                ConfirmModal(
                    f"Install {tool_key} ({rel['tag']})",
                    f"Asset: {asset['name']} ({asset['size'] // 1024} KiB)\nFolder: {dest}",
                    "Download & Install",
                ),
                on_confirm,
            )

        def _install_github_worker(self, owner, repo, asset, tool_key, display_name, tag):
            try:
                result = install_github_release(owner, repo, asset, tool_name=tool_key, replace=True)
                if not result["executables"]:
                    self.call_from_thread(self._set_activity, f"Unpacked to {result['dir']}, but no executable was found.")
                    return
                reg = Registry()
                reg_key = tool_key if tool_key not in PANEL_TOOLS else result["executables"][0].name.casefold()
                if reg_key not in PANEL_TOOLS:
                    reg.register(
                        reg_key, [str(result["executables"][0])], name=clean(display_name or reg_key, 160),
                        replace=True, managed_dir=result["name"],
                        source={"kind": "github-release", "repo": f"{owner}/{repo}", "tag": tag},
                    )
                self.call_from_thread(self._after_install, reg_key, f"Installed {reg_key} into {result['dir']} — press Enter to launch!")
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                self.call_from_thread(self._set_activity, f"Install failed: {error}")

        def _install_brew_worker(self, formula):
            try:
                brew = shutil.which("brew", path=tool_env()["PATH"])
                if not brew:
                    raise ValueError("Homebrew is not installed on this host")
                env = dict(tool_env(), HOMEBREW_NO_INSTALL_CLEANUP="1")
                res = subprocess.run([brew, "install", "--formula", formula], env=env, capture_output=True, text=True)
                if res.returncode != 0:
                    raise ValueError(clean(res.stderr or res.stdout, 400))
                reg = Registry()
                cmds = reg.formula_commands(formula)
                if cmds:
                    key = Path(cmds[0]).name.casefold()
                    if key not in PANEL_TOOLS:
                        reg.register(key, [cmds[0]], replace=True)
                self.call_from_thread(self._after_install, formula, f"Installed Homebrew formula '{formula}'")
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                self.call_from_thread(self._set_activity, f"Homebrew install failed: {error}")

        def _after_install(self, tool_key, message):
            self.tab_cache.pop("installed", None)
            if self.selected_item and self.selected_item.get("kind") == "catalog":
                self.selected_item["installed"] = True
                self.selected_item["tool"] = tool_key
            self._set_activity(message)
            self.notify(message)

        def action_clone_selected(self):
            item = self.selected_item
            if not item or not item.get("url"):
                self.notify("Select a GitHub-hosted catalog entry to clone", severity="warning")
                return
            gh = parse_github_repo(item["url"])
            if not gh:
                self.notify("Entry does not have a GitHub repository URL", severity="warning")
                return
            owner, repo = gh
            tool_key = re.sub(r"[^a-z0-9+_.@-]", "-", (item["name"] or repo).casefold()).strip("-._@+") or app_id(repo)
            dest = managed_app_dir(tool_key)
            def on_confirm(ok):
                if ok:
                    self._set_activity(f"Cloning {owner}/{repo} into {dest}…")
                    self.run_worker(lambda: self._clone_worker(owner, repo, tool_key, item["name"]), exclusive=True, thread=True)
            self.push_screen(
                ConfirmModal(
                    f"Clone {owner}/{repo}",
                    f"Destination: {dest}\nNo build or install scripts are run automatically.",
                    "Clone Repo",
                ),
                on_confirm,
            )

        def _clone_worker(self, owner, repo, tool_key, display_name):
            try:
                cloned = clone_github_repo(owner, repo, tool_name=tool_key, replace=True)
                msg = f"Cloned into {cloned['dir']}"
                if cloned["executables"] and tool_key not in PANEL_TOOLS:
                    Registry().register(
                        tool_key, [str(cloned["executables"][0])], name=clean(display_name or tool_key, 160),
                        replace=True, managed_dir=cloned["name"],
                        source={"kind": "github-repo", "repo": f"{owner}/{repo}"},
                    )
                    msg += f" · registered {cloned['executables'][0].name}"
                if cloned["readme"]:
                    msg += "\n\n--- README ---\n" + cloned["readme"][:800]
                self.call_from_thread(self._after_install, tool_key, msg)
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                self.call_from_thread(self._set_activity, f"Clone failed: {error}")

        def action_uninstall_selected(self):
            item = self.selected_item
            if not item or item["kind"] != "local" or not item.get("managed_dir"):
                self.notify("Visual uninstall removes managed apps under ~/.local/share/command-center/apps/", severity="warning")
                return
            folder = managed_app_dir(item["managed_dir"])
            def on_confirm(ok):
                if ok:
                    remove_managed_app_dir(item["managed_dir"])
                    Registry().unregister(item["id"])
                    self.notify(f"Removed {item['name']} ({folder})")
                    self.tab_cache.pop("installed", None)
                    self._load_active_tab(refresh=False)
            self.push_screen(
                ConfirmModal(f"Uninstall {item['name']}", f"Delete managed folder:\n  {folder}\n\nPreferences and profiles are retained.", "Delete Folder"),
                on_confirm,
            )

        def action_copy_url(self):
            item = self.selected_item
            url = item.get("url") if item else ""
            if not url:
                self.notify("No URL for this item", severity="warning")
                return
            encoded = base64.b64encode(url.encode("utf-8")).decode("ascii")
            sys.stdout.write(f"\033]52;c;{encoded}\007")
            sys.stdout.flush()
            self.notify(f"Copied URL: {url}")

        def action_add_host(self):
            def on_saved(saved_id):
                if saved_id:
                    self.tab_cache.pop("remotes", None)
                    self.tab_cache.pop("installed", None)
                    self.notify(f"Saved remote host '{saved_id}'")
                    self._load_active_tab(refresh=False)
            self.push_screen(HostFormModal(existing=None), on_saved)

        def action_edit_host(self):
            item = self.selected_item
            if not item or item.get("kind") != "remote":
                self.notify("Select a remote host item on the Remote Servers tab to edit it", severity="warning")
                return
            try:
                record = HostRegistry().get(item["host"])
            except ValueError as error:
                self.notify(str(error), severity="error")
                return
            def on_saved(saved_id):
                if saved_id:
                    self.tab_cache.pop("remotes", None)
                    self.tab_cache.pop("installed", None)
                    self.notify(f"Updated remote host '{saved_id}'")
                    self._load_active_tab(refresh=False)
            self.push_screen(HostFormModal(existing=record), on_saved)

        def action_refresh_tab(self):
            self._load_active_tab(refresh=True)

    CommandCenterStoreApp().run()
    return 0
