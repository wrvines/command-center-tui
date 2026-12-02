"""Organized per-app installs under ~/.local/share/command-center/apps/<name>/ (GitHub releases & clones)."""
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from cc import paths, sanitize, tool_env
from cc_apps import app_id

MAX_API_BYTES = 8 * 1024 * 1024
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_EXTRACT_BYTES = 256 * 1024 * 1024
MAX_EXTRACT_FILES = 4000
OWNER_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}\Z')
REPO_RE = re.compile(r'[A-Za-z0-9._-]{1,100}\Z')
SKIP_EXTS = (
    '.sha256', '.sha512', '.sha1', '.md5', '.sig', '.asc', '.sbom', '.spdx',
    '.deb', '.rpm', '.msi', '.exe', '.dmg', '.pkg', '.apk', '.snap', '.flatpak',
    '.txt', '.md', '.json', '.yml', '.yaml', '.xml', '.pdf', '.1', '.man',
)
ARCHIVE_EXTS = ('.tar.gz', '.tgz', '.tar.xz', '.txz', '.tar.bz2', '.tbz2', '.tar', '.zip')
NON_EXEC_NAMES = frozenset({'readme', 'license', 'copying', 'changelog', 'install', 'makefile', 'dockerfile'})
NON_EXEC_EXTS = frozenset({
    '.md', '.txt', '.rst', '.json', '.toml', '.yaml', '.yml', '.xml', '.html', '.css',
    '.man', '.1', '.2', '.3', '.5', '.7', '.8', '.png', '.svg', '.jpg', '.gif', '.ico',
    '.c', '.h', '.rs', '.go', '.lock', '.sum', '.mod', '.desktop', '.service', '.zsh', '.fish', '.bash', '.ps1',
})


def managed_apps_root(data_dir=None):
    return (Path(data_dir) if data_dir is not None else paths()[1]) / 'apps'


def managed_app_dir(name, data_dir=None):
    key = app_id(name)
    root = managed_apps_root(data_dir)
    target = root / key
    if target.parent != root:
        raise ValueError('Invalid managed app folder name')
    return target


def parse_github_repo(value):
    """Extract (owner, repo) from a GitHub HTTPS URL or `owner/repo` slug; return None otherwise."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if '://' in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            return None
        if parts.scheme != 'https' or (parts.hostname or '').casefold() not in ('github.com', 'www.github.com'):
            return None
        segments = [seg for seg in parts.path.split('/') if seg]
        if len(segments) < 2:
            return None
        owner, repo = segments[0], segments[1]
    else:
        segments = text.split('/')
        if len(segments) != 2:
            return None
        owner, repo = segments
    if repo.endswith('.git'):
        repo = repo[:-4]
    if not OWNER_RE.fullmatch(owner) or not REPO_RE.fullmatch(repo) or repo in ('.', '..'):
        return None
    return owner, repo


def _https_url(value):
    try:
        parts = urlsplit(str(value or ''))
        if parts.scheme == 'https' and parts.hostname and not parts.username and not parts.password:
            return value
    except ValueError:
        pass
    raise ValueError('Only HTTPS download URLs are permitted')


def download_file(url, dest, max_bytes=MAX_ARCHIVE_BYTES, headers=()):
    url = _https_url(url)
    cmd = [
        'curl', '--disable', '--fail', '--silent', '--show-error', '--location',
        '--proto', '=https', '--proto-redir', '=https',
        '--connect-timeout', '10', '--max-time', '120', '--max-filesize', str(max_bytes),
        '-A', 'command-center-tui',
    ]
    for header in headers:
        cmd += ['-H', header]
    cmd += ['--output', str(dest), url]
    result = subprocess.run(cmd, env=tool_env(), capture_output=True, text=True, timeout=130)
    if result.returncode:
        raise ValueError('Download failed: ' + sanitize(result.stderr).strip()[:300])
    if dest.stat().st_size > max_bytes:
        raise ValueError('Downloaded file exceeded size limit')
    return dest


def fetch_github_release(owner, repo, fetch=None):
    """Fetch the latest GitHub release metadata for `owner/repo`."""
    api_url = f'https://api.github.com/repos/{owner}/{repo}/releases/latest'
    if fetch is not None:
        raw = fetch(api_url)
    else:
        with tempfile.TemporaryDirectory(prefix='cc-gh-api-') as temp:
            target = Path(temp) / 'release.json'
            download_file(api_url, target, max_bytes=MAX_API_BYTES,
                          headers=('Accept: application/vnd.github+json',))
            raw = target.read_text(encoding='utf-8')
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get('assets'), list):
        raise ValueError(f'No GitHub release assets found for {owner}/{repo}')
    assets = []
    for item in data['assets']:
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or '').strip()
        url = str(item.get('browser_download_url') or '').strip()
        size = item.get('size', 0)
        if not name or not url or not isinstance(size, int) or size < 0:
            continue
        try:
            _https_url(url)
        except ValueError:
            continue
        assets.append(dict(name=sanitize(name).strip()[:200], url=url, size=size))
    return dict(
        owner=owner,
        repo=repo,
        tag=sanitize(str(data.get('tag_name') or 'latest')).strip()[:80],
        html_url=str(data.get('html_url') or f'https://github.com/{owner}/{repo}/releases'),
        body=sanitize(str(data.get('body') or '')).strip()[:2000],
        assets=assets,
    )


def _norm_arch(machine=None):
    m = (machine or platform.machine() or '').casefold()
    if m in ('x86_64', 'amd64', 'x64'):
        return 'amd64'
    if m in ('aarch64', 'arm64'):
        return 'arm64'
    if m in ('armv7l', 'armv7', 'armhf'):
        return 'armv7'
    return m


def _norm_os(system=None):
    s = (system or sys.platform).casefold()
    if s.startswith('linux'):
        return 'linux'
    if s == 'darwin':
        return 'darwin'
    return s


def select_release_assets(assets, system=None, machine=None):
    """Filter and rank release assets matching this host's OS and CPU architecture."""
    os_name = _norm_os(system)
    arch = _norm_arch(machine)
    os_tokens = ('linux',) if os_name == 'linux' else ('darwin', 'macos', 'osx', 'apple')
    other_os = ('windows', 'win32', 'win64', 'mingw', 'msvc', 'freebsd', 'openbsd', 'netbsd') + (
        ('darwin', 'macos', 'osx', 'apple') if os_name == 'linux' else ('linux',)
    )
    arch_tokens = {
        'amd64': ('x86_64', 'amd64', 'x64'),
        'arm64': ('aarch64', 'arm64'),
        'armv7': ('armv7', 'armhf'),
    }.get(arch, (arch,))
    other_arch = tuple(tok for key, vals in (
        ('amd64', ('x86_64', 'amd64', 'x64', 'i686', 'i386', '386')),
        ('arm64', ('aarch64', 'arm64')),
        ('armv7', ('armv7', 'armv6', 'armhf')),
        ('other', ('ppc64', 's390x', 'riscv64', 'mips', 'loongarch')),
    ) if key != arch for tok in vals)

    ranked = []
    for asset in assets:
        lname = asset['name'].casefold()
        if any(lname.endswith(ext) for ext in SKIP_EXTS):
            continue
        if any(tok in lname for tok in other_os):
            continue
        if any(tok in lname for tok in other_arch) and not any(tok in lname for tok in arch_tokens):
            continue
        score = 0
        if any(tok in lname for tok in os_tokens):
            score += 40
        if any(tok in lname for tok in arch_tokens):
            score += 40
        if any(lname.endswith(ext) for ext in ARCHIVE_EXTS):
            score += 10
        if os_name == 'linux' and 'musl' in lname:
            score += 5
        if score >= 40:
            ranked.append((score, asset))
    ranked.sort(key=lambda pair: (-pair[0], pair[1]['name'].casefold()))
    return [asset for _, asset in ranked]


def _safe_target(dest_root, member_name):
    dest_root = dest_root.resolve()
    rel = Path(member_name)
    if rel.is_absolute() or '..' in rel.parts:
        raise ValueError('Refusing unsafe archive member path: ' + sanitize(member_name))
    target = (dest_root / rel).resolve()
    if target != dest_root and dest_root not in target.parents:
        raise ValueError('Refusing archive path escaping app folder: ' + sanitize(member_name))
    return target


def safe_extract_archive(archive_path, dest_dir):
    """Safely extract tar/zip archives into dest_dir, rejecting path traversal, links, and bombs."""
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    lname = archive_path.name.casefold()
    total_bytes = 0
    file_count = 0

    if lname.endswith('.zip'):
        with zipfile.ZipFile(archive_path, 'r') as zf:
            for info in zf.infolist():
                file_count += 1
                if file_count > MAX_EXTRACT_FILES:
                    raise ValueError('Archive contains too many files')
                # Reject symlinks encoded in unix external_attr
                if (info.external_attr >> 16) & 0o170000 == 0o120000:
                    raise ValueError('Refusing symlink inside zip archive: ' + sanitize(info.filename))
                target = _safe_target(dest_dir, info.filename)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                total_bytes += info.file_size
                if total_bytes > MAX_EXTRACT_BYTES:
                    raise ValueError('Archive exceeds maximum unpacked size')
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, 'r') as src, target.open('wb') as out:
                    shutil.copyfileobj(src, out, length=65536)
                unix_mode = (info.external_attr >> 16) & 0o777
                if unix_mode & 0o111:
                    target.chmod(0o755)
        return

    if any(lname.endswith(ext) for ext in ('.tar.gz', '.tgz', '.tar.xz', '.txz', '.tar.bz2', '.tbz2', '.tar')):
        with tarfile.open(archive_path, 'r:*') as tf:
            for member in tf.getmembers():
                file_count += 1
                if file_count > MAX_EXTRACT_FILES:
                    raise ValueError('Archive contains too many files')
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError('Refusing link or special file in archive: ' + sanitize(member.name))
                target = _safe_target(dest_dir, member.name)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isfile():
                    continue
                total_bytes += member.size
                if total_bytes > MAX_EXTRACT_BYTES:
                    raise ValueError('Archive exceeds maximum unpacked size')
                target.parent.mkdir(parents=True, exist_ok=True)
                src = tf.extractfile(member)
                if src is not None:
                    with src, target.open('wb') as out:
                        shutil.copyfileobj(src, out, length=65536)
                    if member.mode & 0o111:
                        target.chmod(0o755)
        return

    # Standalone raw binary
    target = _safe_target(dest_dir, archive_path.name)
    shutil.copy2(archive_path, target)
    target.chmod(0o755)


def _looks_like_binary_or_script(path):
    try:
        with path.open('rb') as handle:
            head = handle.read(4)
    except OSError:
        return False
    return head.startswith((b'\x7fELF', b'#!')) or head in (
        b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf', b'\xca\xfe\xba\xbe', b'\xce\xfa\xed\xfe'
    )


def find_app_executables(app_dir, preferred_names=()):
    """Discover executable candidates inside an installed app directory (depth <= 3)."""
    app_dir = Path(app_dir)
    preferred = {name.casefold() for name in preferred_names if name}
    candidates = []
    for root, dirs, files in os.walk(app_dir):
        rel_parts = Path(root).relative_to(app_dir).parts
        if len(rel_parts) >= 3:
            dirs[:] = []
        dirs[:] = [d for d in dirs if not d.startswith('.') and d.casefold() not in ('doc', 'docs', 'man', 'completions', 'test', 'tests')]
        for filename in sorted(files):
            if filename.startswith('.'):
                continue
            path = Path(root) / filename
            if path.is_symlink() or not path.is_file():
                continue
            stem_lower = path.stem.casefold()
            if stem_lower in NON_EXEC_NAMES or path.suffix.casefold() in NON_EXEC_EXTS:
                continue
            is_exec = os.access(path, os.X_OK)
            if not is_exec and _looks_like_binary_or_script(path):
                path.chmod(0o755)
                is_exec = True
            if is_exec:
                candidates.append(path)
    # Prefer exact matches to tool/repo name, then shorter paths
    candidates.sort(key=lambda p: (0 if p.name.casefold() in preferred else 1, len(p.parts), p.name.casefold()))
    return candidates


def install_github_release(owner, repo, asset, tool_name=None, data_dir=None, replace=False, downloader=None):
    """Download and safely unpack a GitHub release asset into ~/.local/share/command-center/apps/<name>/."""
    key = app_id(tool_name or repo)
    root = managed_apps_root(data_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = managed_app_dir(key, data_dir=data_dir)
    if target.is_symlink():
        raise ValueError('Refusing to overwrite symlinked app directory: ' + str(target))
    if target.exists() and not replace:
        raise ValueError(f'App directory already exists: {target}. Use replace or uninstall first.')

    with tempfile.TemporaryDirectory(prefix='.staging-' + key + '-', dir=root) as staging_str:
        staging = Path(staging_str)
        dl_dir = staging / 'dl'
        dl_dir.mkdir(mode=0o700)
        archive = dl_dir / Path(asset['name']).name
        if downloader is not None:
            downloader(asset['url'], archive)
        else:
            download_file(asset['url'], archive, max_bytes=MAX_ARCHIVE_BYTES)
        unpacked = staging / 'app'
        safe_extract_archive(archive, unpacked)
        if target.exists():
            shutil.rmtree(target)
        unpacked.replace(target)

    executables = find_app_executables(target, preferred_names=(key, repo))
    return dict(name=key, dir=target, executables=executables)


def clone_github_repo(owner, repo, tool_name=None, data_dir=None, replace=False):
    """Clone a GitHub repository into ~/.local/share/command-center/apps/<name>/ without running build scripts."""
    key = app_id(tool_name or repo)
    root = managed_apps_root(data_dir)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = managed_app_dir(key, data_dir=data_dir)
    if target.is_symlink():
        raise ValueError('Refusing to overwrite symlinked app directory: ' + str(target))
    if target.exists() and not replace:
        raise ValueError(f'App directory already exists: {target}. Use replace or uninstall first.')
    git_bin = shutil.which('git', path=tool_env()['PATH'])
    if not git_bin:
        raise ValueError('git is required to clone repositories')
    repo_url = f'https://github.com/{owner}/{repo}.git'
    with tempfile.TemporaryDirectory(prefix='.clone-' + key + '-', dir=root) as staging_str:
        staging = Path(staging_str) / 'repo'
        result = subprocess.run(
            [git_bin, '-c', 'core.hooksPath=/dev/null', 'clone', '--depth', '1', '--', repo_url, str(staging)],
            env=tool_env(), capture_output=True, text=True, timeout=180,
        )
        if result.returncode:
            raise ValueError('git clone failed: ' + sanitize(result.stderr).strip()[:400])
        if target.exists():
            shutil.rmtree(target)
        staging.replace(target)

    readme_text = ''
    for candidate in ('README.md', 'README.rst', 'README.txt', 'README', 'readme.md'):
        rpath = target / candidate
        if rpath.is_file() and not rpath.is_symlink():
            readme_text = sanitize(rpath.read_text(encoding='utf-8', errors='replace')[:8192])
            break
    executables = find_app_executables(target, preferred_names=(key, repo))
    return dict(name=key, dir=target, executables=executables, readme=readme_text)


def remove_managed_app_dir(managed_name, data_dir=None):
    """Safely remove a managed app directory confined strictly inside <data>/apps/."""
    key = app_id(managed_name)
    root = managed_apps_root(data_dir).resolve()
    target = (root / key)
    if target.is_symlink():
        raise ValueError('Refusing to remove a symlinked app directory: ' + str(target))
    resolved = target.resolve()
    if resolved.parent != root:
        raise ValueError('Refusing to remove a path outside the managed apps directory')
    if target.exists():
        shutil.rmtree(target)
    return target
