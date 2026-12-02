"""Private remote host registry and safe SSH command builder; never reads or stores credentials."""
import fcntl
import json
import os
import re
import shlex
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from cc import paths, sanitize, tool_env
from cc_apps import app_id

HOST_ID = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z')
SSH_TARGET = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9._:@\[\]-]{0,254}\Z')
SERVICE_NAME = re.compile(r'[a-zA-Z0-9][a-zA-Z0-9_.@:-]{0,127}\Z')
DEFAULT_AUTO_START_TOOLS = frozenset({'nvtop', 'btop', 'htop', 'abtop', 'glances', 'nvitop', 'iotop', 'iftop', 'overview'})
PRESET_TOOLS = {
    'nvtop': ('nvtop (GPU monitor)', ['nvtop'], True),
    'btop': ('btop (system monitor)', ['btop'], True),
    'htop': ('htop (process monitor)', ['htop'], True),
    'abtop': ('abtop (AI agents)', ['abtop'], True),
    'lazydocker': ('Lazydocker', ['lazydocker'], False),
    'lazygit': ('Lazygit', ['lazygit'], False),
}


def host_id(value):
    if not isinstance(value, str) or not HOST_ID.fullmatch(value):
        raise ValueError('Host names must start with a letter or number and contain only letters, numbers, dots, underscores, or hyphens')
    return value.casefold()


def ssh_target(value):
    if not isinstance(value, str):
        raise ValueError('SSH target must be text')
    cleaned = value.strip()
    if not cleaned or cleaned.startswith('-') or not SSH_TARGET.fullmatch(cleaned):
        raise ValueError('SSH target must be an alias or user@host without spaces, flags, or shell syntax')
    return cleaned


def _valid_label(value, field, limit=160):
    if not isinstance(value, str) or len(value) > limit or any(unicodedata.category(ch)[0] == 'C' for ch in value):
        raise ValueError(field + ' must be printable single-line text')
    return value.strip()


def valid_endpoint_url(value):
    if not isinstance(value, str) or any(ch.isspace() or unicodedata.category(ch)[0] == 'C' for ch in value):
        raise ValueError('Endpoint URL must be a valid http:// or https:// URL without spaces')
    parts = urlsplit(value.strip())
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise ValueError('Endpoint URL must be http:// or https:// with a hostname and no embedded credentials')
    return value.strip().rstrip('/')


def valid_service_name(value):
    if not isinstance(value, str) or not SERVICE_NAME.fullmatch(value.strip()):
        raise ValueError('Service name must start with a letter or number and contain no spaces or shell syntax')
    return value.strip()


def _valid_remote_argv(argv):
    if (not isinstance(argv, list) or not argv or len(argv) > 256 or
            any(not isinstance(arg, str) or not arg or '\0' in arg or
                any(unicodedata.category(ch)[0] == 'C' for ch in arg) for arg in argv)):
        raise ValueError('Remote command must be a non-empty list of printable arguments')
    return list(argv)


def ssh_config_hosts(ssh_config=None):
    """Extract concrete Host aliases from ~/.ssh/config without touching keys or secrets."""
    source = Path(ssh_config) if ssh_config is not None else Path.home() / '.ssh/config'
    try:
        with source.open('rb') as handle:
            raw = handle.read(1024 * 1024 + 1)
    except OSError:
        return []
    if len(raw) > 1024 * 1024:
        return []
    aliases = []
    seen = set()
    for line in raw.decode('utf-8', errors='replace').splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        # Strip inline comments if present and split keyword/value.
        parts = stripped.split('#', 1)[0].strip().split()
        if len(parts) < 2 or parts[0].casefold() != 'host':
            continue
        for token in parts[1:]:
            if any(wild in token for wild in ('*', '?', '!')):
                continue
            if SSH_TARGET.fullmatch(token) and not token.startswith('-'):
                key = token.casefold()
                if key not in seen:
                    seen.add(key)
                    aliases.append(token)
    return aliases


def pane_title(host_record, tool_record=None):
    label = tool_record['name'] if tool_record else 'shell'
    raw = f"{host_record['id']}: {label}"
    return sanitize(raw).replace('\n', ' ').replace('\t', ' ').strip()[:80]


def ssh_command(host_record, tool_record=None, extra_args=(), ssh_bin='ssh'):
    """Build a safe ssh argv array without local shell interpolation."""
    target = ssh_target(host_record['target'])
    port = host_record.get('port')
    if port is not None and (not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535):
        raise ValueError('SSH port must be an integer between 1 and 65535')
    if tool_record is None and extra_args:
        raise ValueError('Specify a remote tool name before passing extra remote arguments')
    command = [ssh_bin]
    if tool_record is not None:
        command.append('-t')
    command += [
        '-o', 'ServerAliveInterval=15',
        '-o', 'ServerAliveCountMax=3',
        '-o', 'ConnectTimeout=10',
    ]
    if port is not None:
        command += ['-p', str(port)]
    command += ['--', target]
    if tool_record is not None:
        argv = _valid_remote_argv([*tool_record['argv'], *extra_args])
        command.append(shlex.join(argv))
    return command


class HostRegistry:
    def __init__(self, config_dir=None, home=None, environ=None):
        config, _, _ = paths()
        self.file = Path(config_dir or config) / 'hosts.json'
        self.home = Path(home or Path.home())
        self.env = dict(tool_env() if environ is None else environ)

    def settings(self):
        if self.file.is_symlink():
            raise ValueError('Refusing to read a symlinked host registry: ' + str(self.file))
        try:
            if self.file.stat().st_size > 1024 * 1024:
                raise ValueError('host registry exceeds 1 MiB')
            data = json.loads(self.file.read_text(encoding='utf-8'))
            if not isinstance(data, dict) or data.get('schema') != 1:
                raise ValueError('unsupported host registry schema')
            if not isinstance(data.get('hosts'), dict):
                raise ValueError('invalid hosts field')
            for key, entry in data['hosts'].items():
                if host_id(key) != key or not isinstance(entry, dict):
                    raise ValueError('invalid host entry: ' + str(key))
                ssh_target(entry.get('target'))
                name = _valid_label(entry.get('name', ''), 'host name', 160)
                if not name:
                    raise ValueError('host name is required')
                _valid_label(entry.get('role', ''), 'host role', 64)
                _valid_label(entry.get('description', ''), 'host description', 300)
                port = entry.get('port')
                if port is not None and (not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535):
                    raise ValueError('invalid SSH port for host: ' + key)
                tools = entry.get('tools', {})
                if not isinstance(tools, dict):
                    raise ValueError('invalid tools for host: ' + key)
                for tool_key, tool in tools.items():
                    if app_id(tool_key) != tool_key or tool_key == 'shell' or not isinstance(tool, dict):
                        raise ValueError('invalid remote tool name: ' + str(tool_key))
                    if not _valid_label(tool.get('name', ''), 'tool name', 160):
                        raise ValueError('remote tool name is required')
                    _valid_remote_argv(tool.get('argv'))
                    if not isinstance(tool.get('auto_start', False), bool):
                        raise ValueError('auto_start must be a boolean')
                endpoints = entry.get('endpoints', [])
                if not isinstance(endpoints, list):
                    raise ValueError('invalid endpoints for host: ' + key)
                for ep in endpoints:
                    if not isinstance(ep, dict):
                        raise ValueError('invalid endpoint entry for host: ' + key)
                    if not _valid_label(ep.get('name', ''), 'endpoint name', 80):
                        raise ValueError('endpoint name is required')
                    valid_endpoint_url(ep.get('url', ''))
                    ep_kind = ep.get('kind', 'llama-server')
                    if ep_kind not in ('llama-server', 'openai', 'ollama', 'http'):
                        raise ValueError('unsupported endpoint kind: ' + str(ep_kind))
                services = entry.get('services', [])
                if not isinstance(services, list):
                    raise ValueError('invalid services for host: ' + key)
                for svc in services:
                    valid_service_name(svc)
            return data
        except FileNotFoundError:
            return dict(schema=1, hosts={})
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise ValueError('Cannot read ' + str(self.file) + ': ' + str(error)) from error

    def _update(self, change):
        if self.file.is_symlink():
            raise ValueError('Refusing to replace a symlinked host registry: ' + str(self.file))
        self.file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        lock = os.open(str(self.file) + '.lock', os.O_CREAT | os.O_RDWR, 0o600)
        with os.fdopen(lock, 'a') as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            data = self.settings()
            change(data)
            payload = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
            if len(payload.encode('utf-8')) > 1024 * 1024:
                raise ValueError('Host registry exceeds 1 MiB; existing settings were retained')
            with tempfile.NamedTemporaryFile(mode='w', dir=self.file.parent, delete=False, encoding='utf-8') as output:
                temporary = Path(output.name)
                output.write(payload)
            try:
                temporary.chmod(0o600)
                temporary.replace(self.file)
            finally:
                temporary.unlink(missing_ok=True)

    def hosts(self):
        data = self.settings()
        result = []
        for key, entry in data['hosts'].items():
            record = dict(entry, id=key)
            record.setdefault('role', '')
            record.setdefault('description', '')
            record.setdefault('tools', {})
            record.setdefault('endpoints', [])
            record.setdefault('services', [])
            result.append(record)
        return sorted(result, key=lambda item: item['name'].casefold())

    def get(self, host):
        key = host_id(host)
        data = self.settings()
        entry = data['hosts'].get(key)
        if not entry:
            raise ValueError('Unknown remote host: ' + key + '. Add it with command-center hosts add ' + key + ' SSH_TARGET')
        record = dict(entry, id=key)
        record.setdefault('role', '')
        record.setdefault('description', '')
        record.setdefault('tools', {})
        record.setdefault('endpoints', [])
        record.setdefault('services', [])
        return record

    def add_host(self, host, target, name=None, role='', description='', port=None, tools=None, replace=False):
        key = host_id(host)
        dest = ssh_target(target)
        label = _valid_label(name or host, 'host name', 160)
        if not label:
            raise ValueError('host name is required')
        clean_role = _valid_label(role or '', 'host role', 64)
        clean_desc = _valid_label(description or '', 'host description', 300)
        if port is not None and (not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535):
            raise ValueError('SSH port must be an integer between 1 and 65535')
        tool_map = {}
        for item in tools or ():
            tool_key = app_id(item)
            if tool_key == 'shell':
                continue
            if tool_key in PRESET_TOOLS:
                tool_name, argv, auto = PRESET_TOOLS[tool_key]
            else:
                tool_name, argv, auto = tool_key, [tool_key], tool_key in DEFAULT_AUTO_START_TOOLS
            tool_map[tool_key] = dict(name=tool_name, argv=list(argv), auto_start=auto)

        def change(data):
            existing = data['hosts'].get(key)
            if existing and not replace:
                raise ValueError('Remote host already exists: ' + key + '. Use --replace to update it.')
            merged_tools = dict(existing.get('tools', {})) if existing and not tools else {}
            merged_tools.update(tool_map)
            entry = dict(
                name=label, target=dest, role=clean_role, description=clean_desc, tools=merged_tools,
                endpoints=list(existing.get('endpoints', [])) if existing else [],
                services=list(existing.get('services', [])) if existing else [],
            )
            if port is not None:
                entry['port'] = port
            data['hosts'][key] = entry

        self._update(change)
        return key

    def remove_host(self, host):
        key = host_id(host)

        def change(data):
            if key not in data['hosts']:
                raise ValueError('Unknown remote host: ' + key)
            del data['hosts'][key]

        self._update(change)
        return key

    def add_tool(self, host, tool, argv=None, name=None, auto_start=None, replace=False):
        hkey = host_id(host)
        tkey = app_id(tool)
        if tkey == 'shell':
            raise ValueError('shell is always available on every remote host')
        if argv:
            command = _valid_remote_argv(list(argv))
        elif tkey in PRESET_TOOLS:
            command = list(PRESET_TOOLS[tkey][1])
        else:
            command = [tkey]
        default_name = PRESET_TOOLS[tkey][0] if tkey in PRESET_TOOLS else tkey
        label = _valid_label(name or default_name, 'tool name', 160)
        if not label:
            raise ValueError('tool name is required')
        if auto_start is None:
            auto = PRESET_TOOLS[tkey][2] if tkey in PRESET_TOOLS else (tkey in DEFAULT_AUTO_START_TOOLS)
        else:
            auto = bool(auto_start)

        def change(data):
            entry = data['hosts'].get(hkey)
            if not entry:
                raise ValueError('Unknown remote host: ' + hkey)
            tools = entry.setdefault('tools', {})
            if tkey in tools and not replace:
                raise ValueError('Tool already saved on ' + hkey + ': ' + tkey + '. Use --replace to update it.')
            tools[tkey] = dict(name=label, argv=command, auto_start=auto)

        self._update(change)
        return tkey

    def remove_tool(self, host, tool):
        hkey = host_id(host)
        tkey = app_id(tool)

        def change(data):
            entry = data['hosts'].get(hkey)
            if not entry:
                raise ValueError('Unknown remote host: ' + hkey)
            tools = entry.get('tools', {})
            if tkey not in tools:
                raise ValueError('Tool not saved on ' + hkey + ': ' + tkey)
            del tools[tkey]

        self._update(change)
        return tkey

    def add_endpoint(self, host, name, url, kind='llama-server', replace=False):
        hkey = host_id(host)
        label = _valid_label(name, 'endpoint name', 80)
        if not label:
            raise ValueError('endpoint name is required')
        clean_url = valid_endpoint_url(url)
        if kind not in ('llama-server', 'openai', 'ollama', 'http'):
            raise ValueError('Endpoint kind must be llama-server, openai, ollama, or http')

        def change(data):
            entry = data['hosts'].get(hkey)
            if not entry:
                raise ValueError('Unknown remote host: ' + hkey)
            endpoints = entry.setdefault('endpoints', [])
            for idx, existing in enumerate(endpoints):
                if existing['name'].casefold() == label.casefold():
                    if not replace:
                        raise ValueError('Endpoint already saved on ' + hkey + ': ' + label + '. Use --replace to update it.')
                    endpoints[idx] = dict(name=label, url=clean_url, kind=kind)
                    return
            endpoints.append(dict(name=label, url=clean_url, kind=kind))

        self._update(change)
        return label

    def remove_endpoint(self, host, name):
        hkey = host_id(host)
        target = name.strip().casefold()

        def change(data):
            entry = data['hosts'].get(hkey)
            if not entry:
                raise ValueError('Unknown remote host: ' + hkey)
            endpoints = entry.get('endpoints', [])
            kept = [ep for ep in endpoints if ep['name'].casefold() != target]
            if len(kept) == len(endpoints):
                raise ValueError('Endpoint not found on ' + hkey + ': ' + name)
            entry['endpoints'] = kept

        self._update(change)
        return name

    def add_service(self, host, service):
        hkey = host_id(host)
        svc = valid_service_name(service)

        def change(data):
            entry = data['hosts'].get(hkey)
            if not entry:
                raise ValueError('Unknown remote host: ' + hkey)
            services = entry.setdefault('services', [])
            if svc not in services:
                services.append(svc)

        self._update(change)
        return svc

    def remove_service(self, host, service):
        hkey = host_id(host)
        svc = valid_service_name(service)

        def change(data):
            entry = data['hosts'].get(hkey)
            if not entry:
                raise ValueError('Unknown remote host: ' + hkey)
            services = entry.get('services', [])
            if svc not in services:
                raise ValueError('Service not found on ' + hkey + ': ' + svc)
            entry['services'] = [item for item in services if item != svc]

        self._update(change)
        return svc

    def resolve_remote(self, host, tool=None):
        record = self.get(host)
        if tool is None or tool == '' or tool.casefold() == 'shell':
            return record, None
        tkey = app_id(tool)
        saved = record.get('tools', {}).get(tkey)
        if saved:
            return record, dict(saved, id=tkey)
        # Allow ad-hoc safe single-command remote launch (e.g. ccenter remote llm htop)
        return record, dict(id=tkey, name=tkey, argv=[tkey], auto_start=tkey in DEFAULT_AUTO_START_TOOLS)

    def ssh_config_aliases(self):
        return ssh_config_hosts(self.home / '.ssh/config')
