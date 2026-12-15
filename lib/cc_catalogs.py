"""Public discovery indexes and an fzf picker; catalog text is never executable."""
import base64
import csv
import html
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from cc import ROOT, paths, sanitize, tool_env
from cc_apps import BUILTINS, CATEGORIES, PANEL_TOOLS, Registry, app_id, favorite_key

SOURCES = {
    'terminal-trove': {
        'name': 'Terminal Trove', 'description': 'Terminal tools; full A–Z index or recent-tools feed',
        'url': 'https://terminaltrove.com/list/'},
    'awesome-tuis': {
        'name': 'Awesome TUIs', 'description': 'Community list of interactive terminal applications',
        'url': 'https://raw.githubusercontent.com/rothgar/awesome-tuis/main/README.md'},
    'awesome-cli': {
        'name': 'Awesome CLI/TUI Apps', 'description': 'Broader CLI/TUI collection with categories',
        'url': 'https://raw.githubusercontent.com/toolleeo/awesome-cli-apps-in-a-csv/master/data/apps.csv'},
    'homebrew': {
        'name': 'Homebrew Formulae', 'description': 'General package catalog, including non-TUI tools and libraries',
        'url': 'https://formulae.brew.sh/api/formula.json'},
}
MAX_BYTES = 64 * 1024 * 1024
TTL = 24 * 60 * 60
FORMULA = re.compile(r'[a-z0-9][a-z0-9+_.@-]{0,199}\Z')


def clean(value, limit=1200):
    # sanitize strips ANSI/OSC sequences and control/format characters; collapsing
    # the remaining whitespace also keeps each menu row on one line.
    return ' '.join(sanitize(html.unescape(str(value or ''))).split())[:limit]


def safe_url(value):
    if not isinstance(value, str) or any(ch.isspace() or unicodedata.category(ch)[0] == 'C' for ch in value):
        return ''
    try:
        parts = urlsplit(value)
        if parts.scheme in ('https', 'http') and parts.hostname and not parts.username and not parts.password:
            return value[:4096]
    except ValueError:
        pass
    return ''


def entry(name, description, category, url, formula=''):
    return dict(name=clean(name, 160), description=clean(description), category=clean(category, 160),
                url=safe_url(url), formula=formula if FORMULA.fullmatch(formula) else '')


class TroveIndex(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.item = None
        self.anchor = False

    def handle_starttag(self, tag, attrs):
        if tag == 'li':
            self.item = {'name': [], 'text': [], 'url': ''}
        elif tag == 'a' and self.item is not None and not self.item['url']:
            href = dict(attrs).get('href', '')
            if re.fullmatch(r'/[a-z0-9][a-z0-9-]*/', href):
                self.item['url'] = urljoin(SOURCES['terminal-trove']['url'], href)
                self.anchor = True

    def handle_data(self, data):
        if self.item is not None:
            self.item['text'].append(data)
            if self.anchor:
                self.item['name'].append(data)

    def handle_endtag(self, tag):
        if tag == 'a':
            self.anchor = False
        if tag == 'li' and self.item is not None:
            name = clean(''.join(self.item['name']))
            text = clean(''.join(self.item['text']))
            description = text[len(name):].lstrip(' -–—') if text.startswith(name) else ''
            if name and description and self.item['url']:
                self.rows.append(entry(name, description, 'Terminal tools', self.item['url']))
            self.item = None


def parse_catalog(source, body):
    rows = []
    if source == 'terminal-trove':
        parser = TroveIndex()
        parser.feed(body)
        rows = parser.rows
    elif source == 'awesome-tuis':
        category = 'TUI'
        for line in body.splitlines():
            heading = re.search(r'<h2>(.*?)</h2>', line) or re.match(r'^##\s+(.+)', line)
            if heading:
                category = clean(heading.group(1))
            match = re.match(r'^\s*[-*]\s+\[([^\]]+)\]\((https?://[^\s)]+)\)\s*(.*)', line)
            if match:
                rows.append(entry(match[1], match[3], category, match[2]))
    elif source == 'awesome-cli':
        reader = csv.DictReader(io.StringIO(body))
        if not {'name', 'category', 'description', 'homepage', 'git'}.issubset(reader.fieldnames or []):
            raise ValueError('CLI/TUI source has an unexpected CSV format')
        for row in reader:
            rows.append(entry(row['name'], row['description'], row['category'],
                              safe_url(row.get('homepage')) or row.get('git', '')))
    elif source == 'homebrew':
        data = json.loads(body)
        if not isinstance(data, list):
            raise ValueError('Homebrew source is not a package list')
        for row in data:
            if not isinstance(row, dict) or not isinstance(row.get('name'), str) or not FORMULA.fullmatch(row['name']):
                continue
            name = row['name']
            status = ' [disabled]' if row.get('disabled') else ' [deprecated]' if row.get('deprecated') else ''
            rows.append(entry(name, str(row.get('desc') or '') + status, 'Homebrew formula',
                              'https://formulae.brew.sh/formula/' + name, name))
    else:
        raise ValueError('Unknown catalog: ' + source)
    return normalize(rows)


def parse_feed(body):
    # Text from the network is data; a document type would redefine the language.
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)', body, re.IGNORECASE):
        raise ValueError('Feed document type declarations are not accepted')
    root = ET.fromstring(body)
    ns = '{http://www.w3.org/2005/Atom}'
    rows = []
    for item in root.findall(ns + 'entry'):
        link = next((node.get('href', '') for node in item.findall(ns + 'link')
                     if node.get('rel', 'alternate') == 'alternate'), '')
        description = item.findtext(ns + 'summary', '')
        description = re.sub(r'<[^>]*>', ' ', html.unescape(description))
        rows.append(entry(item.findtext(ns + 'title', ''), description, 'Recently added', link))
    return normalize(rows)


def normalize(rows):
    result = {}
    for row in rows:
        normalized = entry(row.get('name'), row.get('description'), row.get('category'),
                           row.get('url'), row.get('formula', ''))
        if normalized['name'] and normalized['url']:
            result[(normalized['name'].casefold(), normalized['url'])] = normalized
    if not result:
        raise ValueError('Catalog returned no tools; its format may have changed')
    return sorted(result.values(), key=lambda row: row['name'].casefold())


def fetch_text(url):
    with tempfile.TemporaryDirectory(prefix='cc-catalog-download-') as temp:
        target = Path(temp) / 'index'
        # --disable must be the first argument: ignore any user ~/.curlrc defaults.
        result = subprocess.run(['curl', '--disable', '--fail', '--silent', '--show-error', '--location',
                                 '--proto', '=https', '--proto-redir', '=https',
                                 '--connect-timeout', '8', '--max-time', '45', '--max-filesize', str(MAX_BYTES),
                                 '--output', str(target), url], env=tool_env(), capture_output=True,
                                text=True, timeout=50)
        if result.returncode:
            raise ValueError('Download failed: ' + clean(result.stderr, 300))
        if target.stat().st_size > MAX_BYTES:
            raise ValueError('Catalog exceeded the download size limit')
        return target.read_text(encoding='utf-8-sig')


def load_catalog(source, refresh=False, cache_dir=None, fetch=None):
    if source not in SOURCES:
        raise ValueError('Unknown catalog: ' + source)
    folder = Path(cache_dir) if cache_dir is not None else paths()[2] / 'catalogs'
    target = folder / (source + '.json')
    cached = None
    try:
        with target.open('rb') as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) <= MAX_BYTES:
            candidate = json.loads(raw)
            if candidate['schema'] == 1 and candidate['source'] == source:
                candidate['entries'] = normalize(candidate['entries'])
                candidate['fetched_at'] = float(candidate['fetched_at'])
                candidate['coverage'] = clean(candidate['coverage'], 160)
                cached = candidate
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    if cached and not refresh and 0 <= time.time() - cached['fetched_at'] < TTL:
        return dict(cached, stale=False, warning='')
    fetch = fetch or fetch_text
    try:
        coverage = 'full index'
        try:
            rows = parse_catalog(source, fetch(SOURCES[source]['url']))
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            if source != 'terminal-trove' or (cached and cached['coverage'] == 'full index'):
                raise
            rows = parse_feed(fetch('https://terminaltrove.com/new.xml'))
            coverage = 'recent feed (full index unavailable)'
        result = dict(schema=1, source=source, fetched_at=time.time(), coverage=coverage, entries=rows)
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile(mode='w', dir=folder, delete=False, encoding='utf-8') as handle:
            temporary = Path(handle.name)
            json.dump(result, handle, ensure_ascii=False)
        try:
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
        return dict(result, stale=False, warning='')
    except (ValueError, OSError, csv.Error, ET.ParseError, subprocess.TimeoutExpired) as error:
        if cached:
            return dict(cached, stale=True, warning=clean(str(error), 300))
        detail = clean(str(error), 300)
        if source == 'terminal-trove' and '403' in detail:
            detail = ("blocked by Cloudflare browser check on terminaltrove.com; "
                      "use 'Open catalog in browser' or browse Awesome TUIs / Awesome CLI / Homebrew")
        raise ValueError(SOURCES[source]['name'] + ' is unavailable: ' + detail) from error


def picker_env():
    env = tool_env()
    # This menu has its own bindings; user fzf startup hooks must not run on fetched text.
    for name in ('FZF_DEFAULT_OPTS', 'FZF_DEFAULT_OPTS_FILE', 'FZF_DEFAULT_COMMAND'):
        env.pop(name, None)
    return env


def _clip_pad(text, width, clip=True):
    if width <= 0:
        return ''
    if clip and len(text) > width:
        return (text[:width - 1] + '…') if width > 1 else text[:width]
    return text.ljust(width)


def _format_fzf_lines(rows, columns=None, name_search=False):
    if columns is None:
        columns = shutil.get_terminal_size((120, 30)).columns
    # Account for fzf rounded border (2), pointer/gutter (3), and up to two 2-space tabstops (4).
    inner = max(44, int(columns) - 10)
    cleaned = [
        (clean(row['name'], 160), clean(row.get('description', ''), 500), clean(row.get('category', ''), 160))
        for row in rows
    ]
    has_desc = any(desc for _, desc, _ in cleaned)
    has_cat = any(cat for _, _, cat in cleaned)
    if not has_desc and not has_cat:
        return '\n'.join(f'{index}\t{name}\t\t' for index, (name, _, _) in enumerate(cleaned)) + '\n'

    max_name = max(len(name) for name, _, _ in cleaned)
    max_cat = max((len(cat) for _, _, cat in cleaned), default=0) if has_cat else 0
    name_w = min(max_name, max(20, int(inner * 0.30)))
    cat_w = min(max_cat, max(12, int(inner * 0.22))) if has_cat else 0
    if has_desc:
        desc_w = max(16, inner - name_w - (cat_w + 2 if has_cat else 0) - 2)
    else:
        desc_w = 0
        name_w = max(name_w, inner - (cat_w + 2 if has_cat else 0))

    lines = []
    for index, (name, desc, cat) in enumerate(cleaned):
        name_col = _clip_pad(name, name_w, clip=not name_search)
        desc_col = _clip_pad(desc, desc_w, clip=True) if has_desc else ''
        cat_col = _clip_pad(cat, cat_w, clip=True) if has_cat else ''
        lines.append(f'{index}\t{name_col}\t{desc_col}\t{cat_col}')
    return '\n'.join(lines) + '\n'


def choose(rows, prompt, header='', query='', preview=False, refresh=False, name_search=False):
    executable = shutil.which('fzf', path=tool_env()['PATH'])
    if not executable:
        raise ValueError('fzf is required for the menu. Install it with brew install fzf, or use catalogs --source NAME --list.')
    if not rows:
        return None
    with tempfile.TemporaryDirectory(prefix='cc-catalog-picker-') as temp:
        data_file = Path(temp) / 'rows.json'
        data_file.write_text(json.dumps(rows))
        data_file.chmod(0o600)
        command = [executable, '--layout=reverse', '--border=rounded', '--delimiter=\t', '--tabstop=2',
                   '--with-nth=2..', '--print-query',
                   '--prompt=' + prompt + '> ', '--header=' + header,
                   '--query=' + query,
                   '--bind=ctrl-p:toggle-preview,shift-up:preview-up,shift-down:preview-down,ctrl-u:preview-half-page-up,ctrl-d:preview-half-page-down']
        if name_search:
            # --nth addresses the displayed fields after --with-nth hides the row index.
            command += ['--exact', '--no-extended', '--ignore-case', '--nth=1']
        if preview:
            preview_command = shlex.join([sys.executable, '-B', str(Path(__file__).resolve()),
                                          '--preview', str(data_file)]) + ' {1}'
            command += ['--preview=' + preview_command, '--preview-window=down:35%:wrap']
        if refresh:
            command += ['--expect=ctrl-r']
        lines = _format_fzf_lines(rows, name_search=name_search)
        result = subprocess.run(command, input=lines, capture_output=True, text=True, env=picker_env())
        if result.returncode in (1, 130):
            return None
        if result.returncode:
            raise ValueError('Picker failed: ' + clean(result.stderr, 300))
        output = result.stdout.splitlines()
        current_query = output.pop(0) if output else query
        if refresh:
            key = output.pop(0) if output else ''
            if key == 'ctrl-r':
                return {'refresh': True, '_query': current_query}
        if not output:
            return None
        try:
            index = int(output[0].split('\t', 1)[0])
            if 0 <= index < len(rows):
                return dict(rows[index], _query=current_query)
        except ValueError:
            pass
        raise ValueError('Picker returned an invalid selection')


def preview_file(path, index):
    rows = json.loads(Path(path).read_text())
    row = rows[int(index)]
    for key in ('name', 'category', 'description', 'url'):
        if row.get(key):
            print(clean(row[key], 4096))
    if row.get('details'):
        print('\n' + clean(row['details'], 4096))
    if row.get('formula'):
        print('\nInstall command: brew install --formula ' + clean(row['formula'], 200))


APP_TOOLS = BUILTINS


def configured_app(row):
    name = row['name'].casefold()
    aliases = {'btop++': 'btop', 'hermes agent': 'hermes', 'codex cli': 'codex'}
    tool = aliases.get(name, name)
    try:
        Registry().resolve(tool)
        return tool
    except ValueError:
        pass
    return None


def launch_app(tool, placement):
    if tool in ('overview', 'store'):
        helper = str(ROOT / ('bin/cc-overview' if tool == 'overview' else 'bin/cc-store'))
        if placement == 'current':
            os.execve(helper, [Path(helper).name], tool_env())
        if placement not in ('new', 'floating') or not os.environ.get('ZELLIJ'):
            raise ValueError('Open the command center first to launch a new or floating pane')
        subprocess.run([str(ROOT / 'bin/command-center'), tool,
                        '--floating' if placement == 'floating' else '--tiled'],
                       env=tool_env(), check=True)
        return
    registry = Registry()
    app = registry.resolve(tool)
    tool = app['tool']
    if placement == 'current':
        command = ([str(ROOT / 'bin/cc-panel'), tool] + (['--compact'] if tool == 'btop' else [])
                   if app['builtin'] else app['argv'])
        os.execvpe(command[0], command, registry.environment())
    if placement not in ('new', 'floating') or not os.environ.get('ZELLIJ'):
        raise ValueError('Open the command center first to launch a new or floating pane')
    command = [str(ROOT / 'bin/command-center'), 'pane', tool]
    if tool == 'btop':
        command.append('--compact')
    if placement == 'floating':
        command.append('--floating')
    subprocess.run(command, env=registry.environment(), check=True)


def floating_menu_target():
    """Find the focused workspace pane underneath this floating menu."""
    if not os.environ.get('ZELLIJ') or not os.environ.get('ZELLIJ_PANE_ID'):
        return None
    pane_id = os.environ['ZELLIJ_PANE_ID'].removeprefix('terminal_')
    if not pane_id.isdecimal():
        raise ValueError('Cannot identify this menu pane')
    zellij = shutil.which('zellij', path=tool_env()['PATH'])
    if not zellij:
        raise ValueError('Zellij is required to locate the workspace pane')
    result = subprocess.run([zellij, 'action', 'list-panes', '--json', '--all'],
                            env=tool_env(), capture_output=True, text=True, check=True, timeout=5)
    panes = json.loads(result.stdout)
    menu = next((pane for pane in panes if pane['id'] == int(pane_id) and not pane.get('is_plugin')), None)
    if not menu:
        raise ValueError('Cannot identify this menu pane')
    if not menu.get('is_floating'):
        return None
    recorded = menu.get('terminal_command') or ''
    launcher = str(ROOT / 'bin/command-center')
    owned_prefixes = (launcher + ' apps --inline', launcher + ' hosts --inline',
                      launcher + ' profile --inline', launcher + ' profiles --inline')
    if not any(recorded == prefix or recorded.startswith(prefix + ' ') for prefix in owned_prefixes):
        try:
            command = shlex.split(recorded)
        except ValueError:
            command = []
        if len(command) < 3 or command[0] != launcher or command[1] not in ('apps', 'hosts', 'profile', 'profiles') or command[2] != '--inline':
            # An explicitly inline picker in a floating shell already owns its intended pane.
            return None
    targets = [pane for pane in panes if pane.get('tab_id') == menu['tab_id']
               and pane.get('is_focused') and not pane.get('is_floating') and not pane.get('is_plugin')
               and not pane.get('is_suppressed') and not pane.get('exited')]
    if len(targets) != 1:
        raise ValueError('Cannot identify one workspace pane behind this menu; run command-center apps from that pane')
    # A suspended starter has no process cwd yet; the menu inherits its launch directory.
    directory = targets[0].get('pane_cwd') or menu.get('pane_cwd') or str(Path.cwd())
    return targets[0]['id'], directory


def app_actions(tool, origin=False):
    actions = []
    if tool:
        if os.environ.get('ZELLIJ'):
            actions += [dict(name='Open in new tiled pane', action='new'),
                        dict(name='Open floating', action='floating')]
        actions.append(dict(name='Open in current pane' if origin else 'Use menu pane', action='current',
                            description=('Close the menu and use the terminal where you typed command-center apps'
                                         if origin else
                                         'Replace the menu; returns to its parent shell when the app exits')))
    return actions


def is_headless_ssh(system=None, environ=None):
    system = system or sys.platform
    env = os.environ if environ is None else environ
    if system == 'darwin':
        return False
    if shutil.which('wslview', path=env.get('PATH', '')):
        return False
    if env.get('SSH_CONNECTION') or env.get('SSH_TTY'):
        return True
    return not env.get('DISPLAY') and not env.get('WAYLAND_DISPLAY')


def open_url(url):
    url = safe_url(url)
    if not url:
        raise ValueError('This entry has no usable project URL')
    if is_headless_ssh():
        if sys.stdout.isatty():
            encoded = base64.b64encode(url.encode('utf-8')).decode('ascii')
            sys.stdout.write(f'\033]52;c;{encoded}\007')
            sys.stdout.write(f'\nProject URL (copied to clipboard where supported):\n  \033]8;;{url}\033\\{url}\033]8;;\033\\\n')
            sys.stdout.flush()
            if sys.stdin.isatty():
                input('\nPress Enter to return. ')
        else:
            print(url)
        return
    program = 'open' if sys.platform == 'darwin' else 'wslview' if shutil.which('wslview') else 'xdg-open'
    subprocess.run([program, url], env=tool_env(), check=True)


def launch_remote(host, tool, placement):
    from cc_hosts import HostRegistry
    registry = HostRegistry()
    host_record, tool_record = registry.resolve_remote(host, tool)
    tool_id = tool_record['id'] if tool_record else None
    if placement == 'current':
        argv = ['cc-remote', host_record['id']] + ([tool_id] if tool_id else [])
        os.execve(str(ROOT / 'bin/cc-remote'), argv, tool_env())
    if placement not in ('new', 'floating') or not os.environ.get('ZELLIJ'):
        raise ValueError('Open the command center first to launch a new or floating pane')
    command = [str(ROOT / 'bin/command-center'), 'remote', host_record['id']]
    if tool_id:
        command.append(tool_id)
    command.append('--floating' if placement == 'floating' else '--tiled')
    subprocess.run(command, env=tool_env(), check=True)


def add_host_menu():
    from cc_hosts import HostRegistry
    registry = HostRegistry()
    aliases = registry.ssh_config_aliases()
    rows = [dict(name='Enter SSH target manually…', manual=True,
                 description='Example: user@100.64.0.10 or an ~/.ssh/config alias')]
    rows += [dict(name=alias, target=alias, description='Alias from ~/.ssh/config') for alias in aliases]
    selected = choose(rows, 'Add remote host',
                      header='Choose an ~/.ssh/config alias or enter a target manually · Esc: back')
    if not selected:
        return
    if selected.get('manual'):
        target = input('SSH target (alias or user@host): ').strip()
        if not target:
            return
    else:
        target = selected['target']
    suggested_id = re.sub(r'[^a-z0-9_.-]', '-', target.split('@')[-1].casefold()).strip('._-') or 'server'
    hid = input('Short host name [' + clean(suggested_id, 64) + ']: ').strip() or suggested_id
    label = input('Display name [' + clean(hid, 160) + ']: ').strip() or hid
    role = input('Role (optional, e.g. llm, media, games): ').strip()
    default_tools = 'nvtop,btop' if role.casefold() == 'llm' else 'btop'
    tools_text = input('Remote tools (comma-separated) [' + default_tools + ']: ').strip() or default_tools
    tools = [item.strip() for item in tools_text.split(',') if item.strip()]
    registry.add_host(hid, target, name=label, role=role, tools=tools)


def add_host_tool_menu(host):
    from cc_hosts import HostRegistry, PRESET_TOOLS
    registry = HostRegistry()
    rows = [dict(name='Custom remote command…', custom=True,
                 description='Example: journalctl -u vllm -f')]
    rows += [dict(name=name, tool=tool_key, argv=argv, auto_start=auto,
                  description=('Auto-start monitor · ' if auto else 'On-demand tool · ') + ' '.join(argv))
             for tool_key, (name, argv, auto) in PRESET_TOOLS.items()]
    selected = choose(rows, 'Add remote tool', header='Host: ' + clean(host, 64) + ' · Esc: back')
    if not selected:
        return
    if selected.get('custom'):
        tool_key = input('Short tool name (e.g. vllm-logs): ').strip()
        if not tool_key:
            return
        command = input('Remote command to run: ').strip()
        if not command:
            return
        argv = shlex.split(command)
        label = input('Display name [' + clean(tool_key, 160) + ']: ').strip() or tool_key
        auto_reply = input('Auto-start when launching a profile? [y/N]: ').strip().casefold()
        registry.add_tool(host, tool_key, argv=argv, name=label, auto_start=auto_reply in ('y', 'yes'))
    else:
        registry.add_tool(host, selected['tool'], argv=selected['argv'],
                          name=selected['name'], auto_start=selected['auto_start'])


def edit_host_menu(host):
    from cc_hosts import HostRegistry
    registry = HostRegistry()
    record = registry.get(host)
    print(f"\nEditing remote host '{record['id']}' (press Enter to keep current value):", flush=True)
    target = input(f"SSH target [{clean(record['target'], 160)}]: ").strip() or record['target']
    label = input(f"Display name [{clean(record['name'], 160)}]: ").strip() or record['name']
    role = input(f"Role [{clean(record.get('role', ''), 64)}]: ").strip()
    if not role:
        role = record.get('role', '')
    registry.add_host(
        record['id'],
        target,
        name=label,
        role=role,
        description=record.get('description', ''),
        port=record.get('port'),
        replace=True,
    )


def add_host_endpoint_menu(host):
    from cc_hosts import HostRegistry
    registry = HostRegistry()
    print(f"\nAdd LLM/HTTP endpoint on '{host}':", flush=True)
    name = input('Endpoint label (e.g. llama-1): ').strip()
    if not name:
        return
    url = input('Base URL (e.g. http://127.0.0.1:8080): ').strip()
    if not url:
        return
    kind = input('Type [llama-server]: ').strip() or 'llama-server'
    registry.add_endpoint(host, name, url, kind=kind, replace=True)


def host_tools_menu(host, origin=False, pick=False):
    from cc_hosts import HostRegistry
    while True:
        registry = HostRegistry()
        record = registry.get(host)
        rows = []
        for tool_key, tool in sorted(record['tools'].items(), key=lambda item: item[1]['name'].casefold()):
            mode = 'auto-start' if tool.get('auto_start') else 'on-demand'
            rows.append(dict(name=tool['name'], tool=tool_key,
                             description=f"{mode} · {shlex.join(tool['argv'])}"))
        rows.append(dict(name='Shell', tool=None, shell=True,
                         description='Interactive SSH shell on ' + record['target']))
        if not pick:
            rows += [
                dict(name='Edit this host…', edit_host=True,
                     description='Change SSH target, display name, or role'),
                dict(name='Add remote tool…', add_tool=True),
                dict(name='Add LLM endpoint…', add_endpoint=True,
                     description='Track a llama-server / OpenAI / Ollama endpoint in overview'),
                dict(name='Remove remote tool…', remove_tool=True),
                dict(name='Remove this host…', remove_host=True),
            ]
        header = (clean(record['name'], 160) + ' (' + clean(record['target'], 160) + ')' +
                  (' · ' + clean(record['role'], 64) if record.get('role') else '') +
                  '\nEnter: choose tool · Esc: back')
        selected = choose(rows, record['id'], header=header)
        if not selected:
            return False
        try:
            if selected.get('edit_host'):
                edit_host_menu(record['id'])
                continue
            if selected.get('add_endpoint'):
                add_host_endpoint_menu(record['id'])
                continue
            if selected.get('add_tool'):
                add_host_tool_menu(record['id'])
                continue
            if selected.get('remove_tool'):
                removable = [dict(name=tool['name'], tool=tool_key, description=shlex.join(tool['argv']))
                             for tool_key, tool in sorted(record['tools'].items())]
                target_tool = choose(removable, 'Remove tool', header='Remove from ' + record['id'] + ' · Esc: back')
                if target_tool:
                    registry.remove_tool(record['id'], target_tool['tool'])
                continue
            if selected.get('remove_host'):
                confirm = choose([dict(name='Back'), dict(name='Remove ' + record['id'], remove=True)],
                                 'Remove host', header='Removes from hosts.json only; ~/.ssh/config is untouched.')
                if confirm and confirm.get('remove'):
                    registry.remove_host(record['id'])
                    return False
                continue
            tool_id = selected.get('tool')
            if pick:
                return {'remote': {'host': record['id'], 'tool': tool_id}}
            app_reg = Registry()
            fav_id = 'remote:' + record['id'] + ':' + (tool_id or 'shell')
            is_fav = fav_id in app_reg.favorites()
            actions = app_actions(tool_id or 'shell', origin=origin)
            actions.append(dict(name='Unpin from favorites' if is_fav else 'Pin to favorites',
                                action='unpin' if is_fav else 'pin'))
            actions.append(dict(name='Back'))
            action = choose(actions, 'Remote action',
                            header=clean(record['name'], 160) + ': ' + clean(selected['name'], 160))
            if not action or 'action' not in action:
                continue
            if action['action'] == 'pin':
                app_reg.pin(fav_id)
                continue
            if action['action'] == 'unpin':
                app_reg.unpin(fav_id)
                continue
            if action['action'] == 'current' and origin:
                return {'remote': {'host': record['id'], 'tool': tool_id}}
            launch_remote(record['id'], tool_id, action['action'])
            return True
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            choose([dict(name='Back')], 'Could not complete action', header=clean(str(error)))


def review_profile_panes(panes):
    """Interactive fzf reviewer allowing the user to toggle auto_start vs. suspended per pane."""
    items = [dict(pane) for pane in panes]
    while True:
        rows = [dict(name='Save profile with these settings', save=True,
                     description='Write the profile layout and metadata')]
        for index, pane in enumerate(items):
            badge = {'auto_start': '[auto-start]', 'suspended': '[suspended]', 'shell': '[shell]'}.get(pane['mode'], pane['mode'])
            rows.append(dict(
                name=f"{badge:13} {pane['tab']} · {pane['label']}",
                index=index,
                description=pane.get('cwd') or 'toggle auto-start / suspended',
            ))
        selected = choose(rows, 'Review panes',
                          header='Enter on a pane toggles auto-start ↔ suspended · Choose Save to finish · Esc: cancel')
        if not selected:
            raise ValueError('Profile save canceled')
        if selected.get('save'):
            return items
        idx = selected['index']
        if items[idx]['kind'] != 'shell':
            items[idx]['mode'] = 'suspended' if items[idx]['mode'] == 'auto_start' else 'auto_start'


def _save_current_session_profile(name, update=False, review=False, make_default=False):
    from cc_hosts import HostRegistry
    from cc_profiles import ProfileRegistry
    launcher = str(ROOT / 'bin/command-center')
    cmd = [launcher, 'profile', 'save', name]
    if update:
        cmd.append('--update')
    if review:
        cmd.append('--review')
    if make_default:
        cmd.append('--default')
    subprocess.run(cmd, env=tool_env(), check=True)


def profiles_menu():
    from cc_profiles import ProfileRegistry, inspect_layout_panes
    from cc_hosts import HostRegistry
    inside_zellij = bool(os.environ.get('ZELLIJ'))
    while True:
        registry = ProfileRegistry()
        rows = []
        if inside_zellij:
            rows.append(dict(name='Save current session as new profile…', save_new=True,
                             description='Capture tabs, directories, theme, auto-start monitors, and remembered apps'))
            if registry.profiles():
                rows.append(dict(name='Update an existing profile from current session…', update_existing=True,
                                 description='Backs up the previous profile first'))
        for item in registry.profiles():
            badge = '★ default · ' if item.get('is_default') else ''
            desc = (f"{badge}theme={item.get('theme', 'command-center')} · "
                    f"{item.get('auto_start_count', 0)} auto-start · "
                    f"{item.get('suspended_count', 0)} remembered · "
                    f"{item.get('shell_count', 0)} shells")
            rows.append(dict(name=item['name'], profile=item['name'], description=desc, is_default=item.get('is_default')))
        if not rows:
            rows.append(dict(name='No profiles saved yet (open inside Zellij to save one)', noop=True))
        selected = choose(rows, 'Profiles', header='Saved workspace profiles · Enter: actions · Esc: back')
        if not selected or selected.get('noop'):
            return False
        try:
            if selected.get('save_new'):
                name = input('Profile name (e.g. mac-mini, laptop): ').strip()
                if not name:
                    continue
                review = input('Review each pane auto-start setting before saving? [y/N]: ').strip().casefold() in ('y', 'yes')
                default_choice = input('Set as default profile for ccenter? [y/N]: ').strip().casefold() in ('y', 'yes')
                _save_current_session_profile(name, update=False, review=review, make_default=default_choice)
                input('\nProfile saved. Press Enter to continue. ')
                continue
            if selected.get('update_existing'):
                existing = [dict(name=item['name'], profile=item['name'],
                                 description=f"Last updated {item.get('updated_at', 'unknown')}")
                            for item in registry.profiles()]
                target = choose(existing, 'Update profile', header='Choose profile to update (previous version is backed up)')
                if not target:
                    continue
                confirm = choose([dict(name='Back'), dict(name='Update ' + target['profile'], confirm=True)],
                                 'Confirm update', header='A timestamped backup will be saved before updating ' + target['profile'])
                if not confirm or not confirm.get('confirm'):
                    continue
                review = input('Review each pane auto-start setting before saving? [y/N]: ').strip().casefold() in ('y', 'yes')
                _save_current_session_profile(target['profile'], update=True, review=review)
                input('\nProfile updated. Press Enter to continue. ')
                continue
            pname = selected['profile']
            actions = []
            if not inside_zellij:
                actions.append(dict(name='Launch / attach profile', action='launch',
                                    description='Opens session cc-' + pname))
            else:
                actions.append(dict(name='Update from current session…', action='update',
                                    description='Saves a timestamped backup first'))
            if selected.get('is_default'):
                actions.append(dict(name='Clear default profile', action='clear_default'))
            else:
                actions.append(dict(name='Set as default profile', action='set_default',
                                    description='Used by `ccenter` after reboot or fresh launch'))
            actions += [
                dict(name='Inspect panes & startup modes', action='inspect'),
                dict(name='Delete profile…', action='delete', description='Saves a backup before removing'),
                dict(name='Back'),
            ]
            action = choose(actions, pname, header='Profile: ' + clean(pname, 64))
            if not action or 'action' not in action:
                continue
            act = action['action']
            if act == 'launch':
                os.execve(str(ROOT / 'bin/command-center'), ['command-center', '--profile', pname], tool_env())
            elif act == 'update':
                confirm = choose([dict(name='Back'), dict(name='Update ' + pname, confirm=True)],
                                 'Confirm update', header='Saves a timestamped backup of ' + pname + ' before overwriting.')
                if confirm and confirm.get('confirm'):
                    _save_current_session_profile(pname, update=True)
                    input('\nProfile updated. Press Enter to continue. ')
            elif act == 'set_default':
                registry.set_default(pname)
            elif act == 'clear_default':
                registry.set_default(None)
            elif act == 'inspect':
                layout_text = registry.read_layout(pname)
                panes = inspect_layout_panes(layout_text, host_registry=HostRegistry(), app_registry=Registry())
                summary_rows = [dict(name=f"[{p['mode']}] {p['tab']} · {p['label']}", description=p['cwd']) for p in panes]
                choose(summary_rows or [dict(name='No panes found')], pname + ' panes', header='Esc or Enter: back')
            elif act == 'delete':
                confirm = choose([dict(name='Back'), dict(name='Delete ' + pname, confirm=True)],
                                 'Delete profile', header='A backup will be saved in profiles/backups/ before deletion.')
                if confirm and confirm.get('confirm'):
                    registry.delete(pname)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            choose([dict(name='Back')], 'Could not complete action', header=clean(str(error)))


def hosts_menu(origin=False, pick=False):
    from cc_hosts import HostRegistry
    while True:
        registry = HostRegistry()
        rows = [dict(name='Unified server overview (all nodes)', overview=True,
                     description='Live CPU/RAM/Disk, GPU VRAM, llama-server models & Docker across your fleet')]
        for record in registry.hosts():
            tools = ', '.join(sorted(record['tools'])) or 'shell only'
            parts = [record['target']]
            if record.get('role'):
                parts.append(record['role'])
            if record.get('endpoints'):
                parts.append(f"{len(record['endpoints'])} LLM endpoint(s)")
            parts.append(tools)
            rows.append(dict(name=record['name'], id=record['id'], description=' · '.join(parts)))
        rows.append(dict(name='Add remote host…', add=True,
                         description='Import from ~/.ssh/config or enter an SSH target'))
        selected = choose(rows, 'Remote servers',
                          header='SSH-linked sibling servers · Enter: pick tool · Esc: back')
        if not selected:
            return False
        try:
            if selected.get('overview'):
                if pick:
                    os.execve(str(ROOT / 'bin/cc-overview'), ['cc-overview'], tool_env())
                actions = app_actions('overview', origin=origin)
                actions.append(dict(name='Back'))
                action = choose(actions, 'Server overview', header='Unified multi-server overview dashboard')
                if not action or 'action' not in action:
                    continue
                if action['action'] == 'current' and origin:
                    return 'overview'
                if action['action'] == 'current':
                    os.execve(str(ROOT / 'bin/cc-overview'), ['cc-overview'], tool_env())
                subprocess.run([str(ROOT / 'bin/command-center'), 'overview',
                                '--floating' if action['action'] == 'floating' else '--tiled'],
                               env=tool_env(), check=True)
                return True
            if selected.get('add'):
                add_host_menu()
                continue
            result = host_tools_menu(selected['id'], origin=origin, pick=pick)
            if result:
                return result
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            choose([dict(name='Back')], 'Could not complete action', header=clean(str(error)))


def install_formula(formula):
    if not FORMULA.fullmatch(formula):
        raise ValueError('Invalid Homebrew formula name')
    executable = shutil.which('brew', path=tool_env()['PATH'])
    if not executable:
        raise ValueError('Homebrew is not installed; use the formula page for other installation options')
    confirm = choose([dict(name='Back'), dict(name='Install ' + formula, install=True)],
                     'Install package', header='Command: brew install --formula ' + formula)
    if not confirm or not confirm.get('install'):
        return
    env = tool_env()
    env['HOMEBREW_NO_INSTALL_CLEANUP'] = '1'
    subprocess.run([executable, 'install', '--formula', formula], env=env, check=True)
    try:
        register_formula(formula)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        print('Package installed. Could not add its launcher: ' + clean(str(error), 500))
    input('\nInstallation finished. Press Enter to return to the catalog. ')


def register_formula(formula):
    registry = Registry()
    commands = registry.formula_commands(formula)
    primary = [path for path in commands if Path(path).name.casefold() == formula]
    if len(primary) == 1 or len(commands) == 1:
        path = (primary or commands)[0]
    elif commands:
        rows = [dict(name=Path(path).name, path=path, description=path) for path in commands]
        selected = choose(rows, 'Add package app', header='Choose the command to add to apps · Esc: skip')
        if not selected:
            return
        path = selected['path']
    else:
        print('No executable found in this package’s bin folder. Use Add to apps for a custom launch command.')
        return
    tool = Path(path).name.casefold()
    if tool in PANEL_TOOLS:
        registry.restore(tool)
    else:
        registry.register(tool, [path])
    print('Available in apps: ' + clean(tool))


def add_app_menu(query=''):
    registry = Registry()
    rows = [dict(name='Enter a command or executable path…', manual=True)]
    rows += [dict(name=name, path=path, description=path) for name, path in sorted(registry.executables().items())]
    selected = choose(rows, 'Add app', query=query, name_search=True,
                      header='Choose an installed command · Clear search to enter a custom path · Esc: back')
    if not selected:
        return
    if selected.get('manual'):
        command = input('Launch command (quote paths with spaces): ').strip()
        if not command:
            return
        argv = shlex.split(command)
    else:
        arguments = input('Arguments (optional): ').strip()
        argv = [selected['path'], *shlex.split(arguments)]
    tool = re.sub(r'[^a-z0-9+_.@-]', '-', Path(argv[0]).name.casefold()).strip('-._@+') or 'app'
    if tool in PANEL_TOOLS:
        registry.restore(tool)
    else:
        name = input('Display name [' + clean(tool) + ']: ').strip() or tool
        existing = registry.settings()['apps'].get(tool)
        replace = False
        if existing:
            action = choose([dict(name='Back'), dict(name='Replace saved launcher', replace=True)],
                            'Save app', header='Existing launcher: ' + clean(shlex.join(existing['argv']), 500))
            if not action or not action.get('replace'):
                return
            replace = True
        registry.register(tool, argv, name=name, replace=replace)


def search_folders_menu():
    registry = Registry()
    while True:
        custom = registry.settings()['folders']
        rows = [dict(name='Add search folder…', add=True)]
        rows += [dict(name=str(path), path=str(path), custom=str(path) in custom,
                      description='Saved folder' if str(path) in custom else 'PATH / common install folder')
                 for path in registry.directories()]
        selected = choose(rows, 'Search folders', header='Folders are scanned directly; subfolders are not searched · Esc: back')
        if not selected:
            return
        if selected.get('add'):
            value = input('Folder to search: ').strip()
            if value:
                registry.add_folder(value)
        elif selected.get('custom'):
            action = choose([dict(name='Back'), dict(name='Remove search folder', remove=True)],
                            'Search folder', header=selected['path'])
            if action and action.get('remove'):
                registry.remove_folder(selected['path'])


def restore_apps_menu():
    registry = Registry()
    data = registry.settings()
    rows = [dict(name=data['apps'].get(tool, {}).get('name', BUILTINS.get(tool, tool)), tool=tool)
            for tool in data['hidden']]
    selected = choose(rows, 'Restore app', header='Choose an app to show again · Esc: back')
    if selected:
        registry.restore(selected['tool'])


def install_github_release_menu(owner, repo, display_name='', origin=False, pick=False):
    from cc_store import (
        fetch_github_release,
        install_github_release,
        managed_app_dir,
        select_release_assets,
    )
    print(f'Checking GitHub releases for {owner}/{repo}…', flush=True)
    release = fetch_github_release(owner, repo)
    assets = select_release_assets(release['assets'])
    if not assets:
        choose([dict(name='Back')], 'No matching release binary',
               header=f"No prebuilt binary matched this OS/architecture in {owner}/{repo} ({release['tag']}).\n"
                      "Try 'Clone GitHub repo into app folder…' or open the project page.")
        return False
    rows = [dict(name=asset['name'], asset=asset,
                 description=f"{asset['size'] // 1024} KiB · {release['tag']}") for asset in assets]
    picked = choose(rows, 'Release asset',
                    header=f"{owner}/{repo} {release['tag']} · Choose asset to install into managed app folder · Esc: back")
    if not picked:
        return False
    asset = picked['asset']
    tool_key = re.sub(r'[^a-z0-9+_.@-]', '-', (display_name or repo).casefold()).strip('-._@+') or app_id(repo)
    dest = managed_app_dir(tool_key)
    replace = dest.exists()
    confirm = choose(
        [dict(name='Back'), dict(name=('Replace ' if replace else 'Install ') + tool_key, install=True)],
        'Confirm GitHub install',
        header=f"Asset: {asset['name']}\nURL: {asset['url']}\nFolder: {dest}",
    )
    if not confirm or not confirm.get('install'):
        return False
    print(f"Downloading and unpacking into {dest}…", flush=True)
    installed = install_github_release(owner, repo, asset, tool_name=tool_key, replace=replace)
    candidates = installed['executables']
    if not candidates:
        input(f"\nUnpacked to {dest}, but no executable was detected. Press Enter to return. ")
        return False
    if len(candidates) == 1:
        chosen_exec = candidates[0]
    else:
        exec_rows = [dict(name=path.name, path=path, description=str(path)) for path in candidates]
        chosen = choose(exec_rows, 'Choose executable', header='Select the binary to register in apps · Esc: skip')
        if not chosen:
            return False
        chosen_exec = chosen['path']
    registry = Registry()
    reg_key = tool_key if tool_key not in PANEL_TOOLS else chosen_exec.name.casefold()
    if reg_key in PANEL_TOOLS:
        registry.restore(reg_key)
    else:
        registry.register(
            reg_key,
            [str(chosen_exec)],
            name=clean(display_name or reg_key, 160),
            replace=True,
            managed_dir=installed['name'],
            source={'kind': 'github-release', 'repo': f'{owner}/{repo}', 'tag': release['tag']},
        )
    print(f"Installed '{reg_key}' in {dest}", flush=True)
    if pick:
        launch_now = choose([dict(name='Launch now in this pane', launch=True), dict(name='Back to store')],
                            'Installed ' + reg_key, header=str(chosen_exec))
        if launch_now and launch_now.get('launch'):
            return reg_key
        return False
    if origin:
        launch_now = choose([dict(name='Open in current pane', launch=True), dict(name='Back to store')],
                            'Installed ' + reg_key, header=str(chosen_exec))
        if launch_now and launch_now.get('launch'):
            return reg_key
        return False
    input('\nInstallation finished. Press Enter to return to the store. ')
    return False


def clone_github_repo_menu(owner, repo, display_name='', origin=False, pick=False):
    from cc_store import clone_github_repo, managed_app_dir
    tool_key = re.sub(r'[^a-z0-9+_.@-]', '-', (display_name or repo).casefold()).strip('-._@+') or app_id(repo)
    dest = managed_app_dir(tool_key)
    replace = dest.exists()
    confirm = choose(
        [dict(name='Back'), dict(name=('Re-clone into ' if replace else 'Clone into ') + str(dest), clone=True)],
        'Clone GitHub repository',
        header=f"Repo: https://github.com/{owner}/{repo}.git\nFolder: {dest}\nNo build or install scripts are run automatically.",
    )
    if not confirm or not confirm.get('clone'):
        return False
    print(f"Cloning {owner}/{repo} into {dest}…", flush=True)
    cloned = clone_github_repo(owner, repo, tool_name=tool_key, replace=replace)
    if cloned['readme']:
        print('\n--- README preview ---\n' + cloned['readme'][:1200] + '\n--- end preview ---\n', flush=True)
    actions = []
    if cloned['executables']:
        actions.append(dict(name='Register discovered executable in apps…', action='register',
                            description=str(cloned['executables'][0])))
    actions.append(dict(name='Open shell in ' + str(dest) + ' (build/inspect)', action='shell'))
    actions.append(dict(name='Done (keep folder for later)', action='done'))
    next_step = choose(actions, 'Cloned ' + tool_key, header='Folder: ' + str(dest))
    if not next_step:
        return False
    if next_step.get('action') == 'register':
        if len(cloned['executables']) == 1:
            chosen_exec = cloned['executables'][0]
        else:
            exec_rows = [dict(name=p.name, path=p, description=str(p)) for p in cloned['executables']]
            chosen = choose(exec_rows, 'Choose executable', header='Select executable to register')
            if not chosen:
                return False
            chosen_exec = chosen['path']
        registry = Registry()
        if tool_key not in PANEL_TOOLS:
            registry.register(
                tool_key, [str(chosen_exec)], name=clean(display_name or tool_key, 160), replace=True,
                managed_dir=cloned['name'], source={'kind': 'github-repo', 'repo': f'{owner}/{repo}'},
            )
            if pick or origin:
                launch_now = choose([dict(name='Launch now in this pane' if pick else 'Open in current pane', launch=True),
                                     dict(name='Back to store')], 'Registered ' + tool_key)
                if launch_now and launch_now.get('launch'):
                    return tool_key
    elif next_step.get('action') == 'shell':
        if os.environ.get('ZELLIJ'):
            subprocess.run([str(ROOT / 'bin/command-center'), 'pane', 'shell', '--cwd', str(dest)],
                           env=tool_env(), check=True)
        else:
            os.chdir(dest)
            os.execve(str(ROOT / 'bin/cc-shell'), ['cc-shell'], tool_env())
    return False


def uninstall_app(tool):
    from cc_store import managed_app_dir, remove_managed_app_dir
    registry = Registry()
    app = registry.resolve(tool)
    tool = app['tool']
    if app.get('managed_dir'):
        folder = managed_app_dir(app['managed_dir'])
        confirm = choose(
            [dict(name='Back'), dict(name='Uninstall ' + app['name'] + ' (remove app folder)', uninstall=True)],
            'Uninstall managed app',
            header=f"Folder: {folder}\nThis removes the app's managed directory and unregisters its launcher.",
        )
        if confirm and confirm.get('uninstall'):
            remove_managed_app_dir(app['managed_dir'])
            registry.unregister(tool)
            input('\nManaged app removed. Press Enter to return to apps. ')
        return
    command = registry.settings()['uninstall'].get(tool)
    if command:
        confirm = choose([dict(name='Back'), dict(name='Uninstall ' + app['name'], uninstall=True)],
                         'Saved uninstall command', header=clean(shlex.join(command), 500))
        if confirm and confirm.get('uninstall'):
            subprocess.run(command, env=registry.environment(), check=True)
            registry.remove(tool)
            input('\nUninstall command finished. Press Enter to return to apps. ')
        return
    formula = registry.homebrew_formula(app)
    if not formula:
        action = choose([dict(name='Back'), dict(name='Remove from apps (keep installed files)', remove=True)],
                        'Manual installation', header=clean(app['name'], 160) + '\n' + clean(app['argv'][0], 500) +
                        '\nNo Homebrew ownership found. Use the original installer/package manager, or save its uninstall command from the app menu.')
        if action and action.get('remove'):
            registry.remove(tool)
        return
    confirm = choose([dict(name='Back'), dict(name='Uninstall ' + formula, uninstall=True)],
                     'Uninstall package', header='Command: brew uninstall --formula ' + formula +
                     '\nThis removes the package and its commands. Command Center preferences are retained.')
    if not confirm or not confirm.get('uninstall'):
        return
    env = dict(registry.environment(), HOMEBREW_NO_AUTO_UPDATE='1')
    brew = shutil.which('brew', path=env['PATH'])
    if not brew:
        raise ValueError('Homebrew is not available')
    subprocess.run([brew, 'uninstall', '--formula', formula], env=env, check=True)
    registry.remove(tool)
    input('\nPackage uninstalled. Press Enter to return to apps. ')


def selected_entry(row, source, origin=False, pick=False):
    from cc_store import parse_github_repo
    tool = configured_app(row)
    actions = app_actions(tool, origin=origin) if not pick else (
        [dict(name='Launch in this pane', action='current')] if tool else []
    )
    if not tool:
        actions.append(dict(name='Add to apps…', action='add'))
    gh = parse_github_repo(row.get('url', ''))
    if source == 'homebrew':
        actions.append(dict(name='Install with Homebrew…', action='install'))
    else:
        actions.append(dict(name='Search Homebrew for this name', action='search'))
    if gh:
        actions.append(dict(name='Install GitHub Release binary…', action='gh-release',
                            description=f"Downloads {gh[0]}/{gh[1]} into managed apps folder"))
        actions.append(dict(name='Clone GitHub repo into app folder…', action='gh-clone',
                            description=f"Clones {gh[0]}/{gh[1]} without running build scripts"))
    actions += [dict(name='Open project / formula page in browser', action='web'), dict(name='Back to results')]
    header = clean(row['name']) + '\n' + clean(row.get('description', ''), 500) + '\n' + row.get('url', '')
    selected = choose(actions, 'Action', header=header)
    if not selected or 'action' not in selected:
        return False
    action = selected['action']
    if action == 'current' and (origin or pick):
        return tool
    if action in ('new', 'floating', 'current'):
        launch_app(tool, action)
        return True
    if action == 'install':
        install_formula(row['formula'])
        if pick or origin:
            installed = configured_app(row)
            if installed:
                return installed
    elif action == 'gh-release' and gh:
        return install_github_release_menu(gh[0], gh[1], display_name=row['name'], origin=origin, pick=pick)
    elif action == 'gh-clone' and gh:
        return clone_github_repo_menu(gh[0], gh[1], display_name=row['name'], origin=origin, pick=pick)
    elif action == 'add':
        add_app_menu(query=row['name'])
    elif action == 'web':
        open_url(row['url'])
    elif action == 'search':
        extra = {'pick': True} if pick else {}
        return browse_source('homebrew', query=row['name'], name_search=True, origin=origin, **extra)
    return False


def browse_source(source, query='', refresh=False, name_search=False, origin=False, pick=False):
    while True:
        try:
            print('Loading ' + SOURCES[source]['name'] + '…', flush=True)
            snapshot = load_catalog(source, refresh=refresh)
        except ValueError as error:
            selected = choose([dict(name='Retry', retry=True),
                               dict(name='Open catalog in browser', web=True), dict(name='Back')],
                              SOURCES[source]['name'], header=clean(error))
            if selected and selected.get('retry'):
                refresh = True
                continue
            if selected and selected.get('web'):
                open_url(catalog_page(source))
            return False
        fetched = time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(snapshot['fetched_at']))
        header = (SOURCES[source]['name'] + ' | ' + snapshot['coverage'] + ' | ' + fetched +
                  (' | STALE CACHE' if snapshot['stale'] else '') +
                  '\nEnter: details/actions · Ctrl+R: refresh · Ctrl+P: preview · Esc: back')
        if snapshot['warning']:
            header += '\n' + snapshot['warning']
        if name_search:
            header += '\nPackage names only · No match? Edit search, or Esc then open the project page for installation.'
        while True:
            selected = choose(snapshot['entries'], 'Package name' if name_search else 'Search',
                              header=header, query=query, preview=True, refresh=True, name_search=name_search)
            if selected is None:
                return False
            query = selected.pop('_query', query)
            if selected.get('refresh'):
                refresh = True
                break
            try:
                result = selected_entry(selected, source, origin=origin, pick=pick)
                if result:
                    return result
            except (ValueError, OSError, subprocess.SubprocessError) as error:
                choose([dict(name='Back to results')], 'Could not complete action', header=clean(error))


def catalog_page(source):
    return {
        'terminal-trove': 'https://terminaltrove.com/list/',
        'awesome-tuis': 'https://github.com/rothgar/awesome-tuis',
        'awesome-cli': 'https://github.com/toolleeo/awesome-cli-apps-in-a-csv',
        'homebrew': 'https://formulae.brew.sh/formula/',
    }[source]


def catalogs_menu(origin=False, pick=False):
    rows = [dict(meta, source=source) for source, meta in SOURCES.items()]
    while True:
        selected = choose(rows, 'Choose catalog', header='Pick a source, then type to search its tools · Esc: back')
        if not selected:
            return False
        result = browse_source(selected['source'], origin=origin, pick=pick)
        if result:
            return result


def _pinned_remote_rows(registry):
    """Build favorite picker rows for pinned remote tools (`remote:HOST:TOOL`)."""
    favorites = [fav for fav in registry.favorites() if fav.startswith('remote:')]
    if not favorites:
        return []
    from cc_hosts import HostRegistry
    try:
        host_reg = HostRegistry()
    except ValueError:
        return []
    rows = []
    for fav in favorites:
        _, rhost, rtool = fav.split(':', 2)
        try:
            host_rec, tool_rec = host_reg.resolve_remote(rhost, None if rtool == 'shell' else rtool)
        except ValueError:
            continue
        tool_label = tool_rec['name'] if tool_rec else 'Shell'
        rows.append(dict(
            name=f"{host_rec['id']}: {tool_label}",
            description=f"SSH · {host_rec['target']}",
            category='★ Favorites · Remote Servers',
            remote_fav=dict(host=host_rec['id'], tool=None if rtool == 'shell' else tool_rec['id'], fav_key=fav),
        ))
    return rows


def apps_menu(pick=False, origin=False):
    query = ''
    while True:
        registry = Registry()
        app_rows = registry.applications()
        remote_favs = _pinned_remote_rows(registry)
        if pick:
            available = [row for row in app_rows if row.get('available')]
            fav_local = [row for row in available if row.get('favorite')]
            other_local = [row for row in available if not row.get('favorite')]
            rows = [dict(name='Shell', panel='shell', category='Shell',
                         description='Open an ordinary shell in this pane')]
            rows += fav_local + remote_favs + other_local
            from cc_hosts import HostRegistry
            try:
                if HostRegistry().hosts():
                    rows.append(dict(name='Remote servers…', remotes=True, category='Remote Servers',
                                     description='Open an SSH tool or shell on a sibling server'))
            except ValueError:
                pass
            rows += [
                dict(name='Weather', panel='weather', category='Utilities',
                     description='Show the configured forecast, then a shell'),
                dict(name='Browse catalogs / App Store…', catalogs=True, category='App Store',
                     description='Terminal Trove · Awesome TUIs · Awesome CLI · Homebrew · GitHub'),
            ]
        else:
            fav_local = [row for row in app_rows if row.get('favorite')]
            other_local = [row for row in app_rows if not row.get('favorite')]
            rows = fav_local + remote_favs + other_local
            rows += [dict(name='Server overview (all nodes)', overview=True, category='Monitoring',
                          description='Live CPU/RAM/Disk, GPU VRAM, llama-server engines & Docker across servers'),
                     dict(name='Remote servers…', remotes=True, category='Remote Servers',
                          description='SSH tiles (nvtop, btop, shells) on sibling servers'),
                     dict(name='Profiles…', profiles=True, category='Workspace',
                          description='Save, update, or set default workspace profiles'),
                     dict(name='Browse catalogs / App Store…', catalogs=True, category='App Store',
                          description='Terminal Trove · Awesome TUIs · Awesome CLI/TUI Apps · Homebrew · GitHub'),
                     dict(name='Visual App Store (Textual)', visual_store=True, category='App Store',
                          description='Tabbed visual store with favorites, release previews & managed installs'),
                     dict(name='Add to apps…', add=True, category='Manage'),
                     dict(name='Search folders…', folders=True, category='Manage'),
                     dict(name='Restore hidden apps…', restore=True, category='Manage'),
                     dict(name='Refresh discovery catalogs…', catalogs_refresh=True, category='Manage')]
        selected = choose(rows, 'Choose an app' if pick else 'Apps', query=query, preview=not pick, refresh=True,
                          header=('Enter: use this pane · Ctrl+R: rescan · Esc: shell' if pick else
                                  'Installed and saved apps · Type app or category · Ctrl+R: rescan · Ctrl+P: details · Esc: close'))
        if not selected:
            return
        query = selected.pop('_query', query)
        try:
            if selected.get('remote_fav'):
                rf = selected['remote_fav']
                if pick:
                    launch_remote(rf['host'], rf['tool'], 'current')
                    return
                actions = app_actions(rf['tool'] or 'shell', origin=origin)
                actions += [dict(name='Unpin from favorites', action='unpin'), dict(name='Back')]
                action = choose(actions, 'Remote favorite', header=clean(selected['name'], 160))
                if not action or 'action' not in action:
                    continue
                if action['action'] == 'unpin':
                    registry.unpin(rf['fav_key'])
                    continue
                if action['action'] == 'current' and origin:
                    return {'remote': {'host': rf['host'], 'tool': rf['tool']}}
                launch_remote(rf['host'], rf['tool'], action['action'])
                return
            if pick and selected.get('panel') in ('shell', 'weather'):
                command = str(ROOT / 'bin/cc-panel')
                os.execve(command, [command, selected['panel']], registry.environment())
            if pick and selected.get('available'):
                launch_app(selected['tool'], 'current')
                return
            if selected.get('refresh'):
                continue
            if selected.get('visual_store'):
                actions = app_actions('store', origin=origin)
                actions.append(dict(name='Back'))
                action = choose(actions, 'Visual App Store', header='Tabbed Textual App Store (falls back to fzf if not installed)')
                if not action or 'action' not in action:
                    continue
                if action['action'] == 'current' and origin:
                    return 'store'
                launch_app('store', action['action'])
                return
            if selected.get('overview'):
                actions = app_actions('overview', origin=origin)
                actions.append(dict(name='Back'))
                action = choose(actions, 'Server overview', header='Unified multi-server overview dashboard')
                if not action or 'action' not in action:
                    continue
                if action['action'] == 'current' and origin:
                    return 'overview'
                if action['action'] == 'current':
                    os.execve(str(ROOT / 'bin/cc-overview'), ['cc-overview'], tool_env())
                subprocess.run([str(ROOT / 'bin/command-center'), 'overview',
                                '--floating' if action['action'] == 'floating' else '--tiled'],
                               env=tool_env(), check=True)
                return
            if selected.get('remotes'):
                result = hosts_menu(origin=origin, pick=pick)
                if isinstance(result, dict) and 'remote' in result:
                    if pick:
                        launch_remote(result['remote']['host'], result['remote']['tool'], 'current')
                        return
                    return result
                if isinstance(result, str) and result:
                    return result
                if result:
                    return None
                continue
            if selected.get('profiles'):
                profiles_menu()
                continue
            if selected.get('catalogs'):
                result = catalogs_menu(origin=origin, pick=pick)
                if result:
                    if pick and isinstance(result, str):
                        launch_app(result, 'current')
                        return
                    return result if isinstance(result, str) else None
                continue
            if selected.get('add'):
                add_app_menu()
                continue
            if selected.get('folders'):
                search_folders_menu()
                continue
            if selected.get('restore'):
                restore_apps_menu()
                continue
            if selected.get('catalogs_refresh'):
                for source in ('awesome-tuis', 'awesome-cli', 'terminal-trove'):
                    print('Refreshing ' + SOURCES[source]['name'] + '…', flush=True)
                    try:
                        load_catalog(source, refresh=True)
                    except ValueError as error:
                        print(clean(str(error)))
                input('Catalog refresh finished. Press Enter to return to apps. ')
                continue
            actions = app_actions(selected['tool'], origin=origin) if selected.get('available') else []
            is_fav = bool(selected.get('favorite'))
            actions.append(dict(name='Unpin from favorites' if is_fav else 'Pin to favorites',
                                action='unpin' if is_fav else 'pin'))
            actions.append(dict(name='Set category…', action='category',
                                description='Current: ' + clean(selected.get('category_name', 'Utilities'), 64)))
            actions += [dict(name='Remove from apps (keep installed files)', action='remove')]
            if selected.get('available'):
                actions.append(dict(name='Uninstall…', action='uninstall'))
                if not selected.get('managed_dir'):
                    actions.append(dict(name='Set uninstall command…', action='set-uninstall'))
            actions.append(dict(name='Back'))
            action = choose(actions, 'App', header=clean(selected['name'], 160) + '\n' +
                            clean(shlex.join(selected['argv']), 500))
            if not action or 'action' not in action:
                continue
            if action['action'] == 'pin':
                registry.pin(selected['tool'])
            elif action['action'] == 'unpin':
                registry.unpin(selected['tool'])
            elif action['action'] == 'category':
                cat_rows = [dict(name=cat, category=cat) for cat in CATEGORIES]
                picked_cat = choose(cat_rows, 'Category', header='Set category for ' + clean(selected['name'], 160))
                if picked_cat:
                    registry.set_category(selected['tool'], picked_cat['category'])
            elif action['action'] == 'current' and origin:
                return selected['tool']
            elif action['action'] == 'remove':
                registry.remove(selected['tool'])
            elif action['action'] == 'uninstall':
                uninstall_app(selected['tool'])
            elif action['action'] == 'set-uninstall':
                value = input('Uninstall command (quote paths with spaces): ').strip()
                if value:
                    registry.set_uninstall(selected['tool'], shlex.split(value))
            else:
                launch_app(selected['tool'], action['action'])
                return
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            choose([dict(name='Back to apps')], 'Could not complete action', header=clean(str(error)))


def run_catalogs(args):
    if args.list:
        if not args.source:
            for source, meta in SOURCES.items():
                print(source + '\t' + meta['name'] + '\t' + meta['description'])
            return 0
        snapshot = load_catalog(args.source, refresh=args.refresh)
        print(SOURCES[args.source]['name'] + ' | ' + snapshot['coverage'] +
              (' | STALE CACHE: ' + snapshot['warning'] if snapshot['stale'] else ''), file=sys.stderr)
        query = args.query.casefold()
        for row in snapshot['entries']:
            if not query or query in ' '.join(row.values()).casefold():
                print('\t'.join(row[key] for key in ('name', 'description', 'category', 'url')))
        return 0
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('Open the menu in an interactive terminal, or add --list')
    if not shutil.which('fzf', path=tool_env()['PATH']):
        raise ValueError('Install the menu dependency: brew install fzf (or use your Linux package manager)')
    if args.source:
        browse_source(args.source, query=args.query, refresh=args.refresh)
    else:
        catalogs_menu()
    return 0


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--preview':
        preview_file(sys.argv[2], sys.argv[3])
