"""Offline skill distribution. A bundle is a ZIP with one <name>/SKILL.md tree."""

from __future__ import annotations

import argparse
import json
import operator
import os
import re
import stat
import sys
import tempfile
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Any, Iterator, NamedTuple

from zero_agent import __version__

_DISABLED = '.zeroagent-disabled'
_INSTALLED = '.zeroagent-installed'
_LOCK = '.zeroagent-lock'
_EXECUTE = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
_MAX_FILES = 256
_MAX_BYTES = 8 * 1024 * 1024
_NUMBER = r'[0-9]{1,9}(?:\.[0-9]{1,9}){0,2}'
_COMPARE = {'==': operator.eq, '!=': operator.ne, '<=': operator.le,
            '>=': operator.ge, '<': operator.lt, '>': operator.gt}


class _SkillError(ValueError):
    """Safe to display; never includes file contents or parser exceptions."""


class _SkillFile(NamedTuple):
    content: bytes
    executable: int


def _parts(version: str) -> tuple[int, ...]:
    values = tuple(map(int, version.split('.')))
    return values + (0,) * (3 - len(values))


def _version(value: Any) -> str:
    if isinstance(value, (int, float, str)) and re.fullmatch(_NUMBER, str(value)):
        return str(value)
    return ''


def compatibility_error(data: dict[str, Any]) -> str:
    """Check optional version and comma-separated ZeroAgent release constraints."""
    if 'version' in data and not _version(data['version']):
        return 'version must be a dotted numeric version (e.g. 1.2.0)'
    if 'requires_zeroagent' not in data:
        return ''
    requirement = data['requires_zeroagent']
    if isinstance(requirement, str) and len(requirement) <= 128:
        for clause in requirement.split(','):
            match = re.fullmatch(r'(==|!=|<=|>=|<|>)\s*(' + _NUMBER + ')', clause.strip())
            if not match:
                break
            op, target = match.groups()
            if not _COMPARE[op](_parts(__version__), _parts(target)):
                return f'requires_zeroagent {op}{target} not satisfied by ZeroAgent {__version__}'
        else:
            return ''
    return 'invalid requires_zeroagent; expected e.g. ">=0.2.0,<1.0"'


def plugin_compatibility_error(entry: Path, is_package: bool) -> str:
    """Read only the optional JSON sidecar, never import a plugin to inspect it."""
    manifest = entry.parent / 'plugin.json' if is_package else entry.with_suffix('.plugin.json')
    try:
        info = manifest.lstat()
        if stat.S_ISREG(info.st_mode) and info.st_size <= 65536:
            data = json.loads(manifest.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return compatibility_error(data)
    except FileNotFoundError:
        return ''
    except (OSError, ValueError, RecursionError):
        pass
    return f'invalid plugin manifest {manifest.name}; expected a JSON object (max 64 KiB)'


def inventory(home: Path) -> list[dict]:
    """Return only public metadata. Directory names are stable management IDs."""
    from .builtin.skills_index import scan_skills

    return [dict(name=name, enabled=enabled, version=meta.version, compatible=meta.compatible)
            for name, _, meta, enabled in scan_skills(home / 'skills')]


def _check_part(part: str) -> None:
    if (not part or part.startswith('.') or part.endswith((' ', '.')) or len(part) > 128
            or re.search(r'[\x00-\x1f\x7f<>:"/\\|?*]', part) or PureWindowsPath(part).is_reserved()):
        raise _SkillError('unsafe skill path: use portable filenames without hidden files or traversal')


def _name(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[^\W_][\w.-]{0,79}', value):
        raise _SkillError('invalid skill name: start with a letter or digit; use letters, digits, . _ -')
    _check_part(value)
    return value


def _refuse_links(*paths: Path) -> None:
    for path in paths:
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if stat.S_ISLNK(info.st_mode) or (
            os.name == 'nt' and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
        ):
            raise _SkillError('cannot modify a linked skill or skills directory')


def _check_lock(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _SkillError('unsafe skill management lock; expected a regular unlinked file')


@contextmanager
def _mutation_lock(home: Path, *, create: bool = False) -> Iterator[Path]:
    root = home / 'skills'
    _refuse_links(root)
    if create:
        root.mkdir(parents=True, exist_ok=True)
    if not root.is_dir():
        raise _SkillError('unknown skill; run zero-agent skills list')

    # The POSIX directory inode survives individual skill swaps and removals.
    # A read-only handle lets managers lock it even when only the skill is writable.
    if os.name == 'nt':
        lock = root / _LOCK
        try:
            _check_lock(lock.lstat())
        except FileNotFoundError:
            pass
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    else:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.name == 'nt':
            import msvcrt

            _check_lock(os.fstat(fd))
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield root
    finally:
        os.close(fd)


def _target(root: Path, name: str) -> Path:
    dest = root / _name(name)
    _refuse_links(dest, dest / 'SKILL.md')
    return dest


def set_enabled(home: Path, name: str, enabled: bool) -> None:
    """Toggle discovery in place, including for pre-existing local skill directories."""
    from .builtin.skills_index import _read_meta_cached, _skill_entries

    with _mutation_lock(home) as root:
        dest = next((entry for entry in _skill_entries(root) if entry.name == name), None)
        if dest is None:
            raise _SkillError('unknown skill; run zero-agent skills list')
        skill_md = dest / 'SKILL.md'
        _refuse_links(dest, skill_md)
        if not skill_md.is_file():
            raise _SkillError('unknown skill; run zero-agent skills list')
        flag = dest / _DISABLED
        if flag.is_symlink() or (flag.exists() and (not flag.is_file() or flag.stat().st_size)):
            raise _SkillError('invalid skill disable marker; inspect the skill directory')
        if enabled:
            if not _read_meta_cached(name, skill_md).compatible:
                raise _SkillError(f'incompatible skill; check requires_zeroagent against {__version__}')
            flag.unlink(missing_ok=True)
        elif not flag.exists():
            flag.touch(exist_ok=False)


def _add(files: dict[str, _SkillFile], path: str, stream: Any, remaining: int, mode: int) -> int:
    content = stream.read(remaining + 1)
    if len(content) > remaining:
        raise _SkillError('skill exceeds 8 MiB uncompressed')
    files[path] = _SkillFile(content, mode & _EXECUTE)
    return remaining - len(content)


def _directory(source: Path) -> dict[str, _SkillFile]:
    files: dict[str, _SkillFile] = {}
    remaining = _MAX_BYTES
    seen: set[str] = set()
    for entry in source.rglob('*'):
        relative = entry.relative_to(source).as_posix()
        if relative in (_INSTALLED, _DISABLED):
            info = entry.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_size == 0:
                continue  # local management state is never redistributed
        _check_part(entry.name)
        if len(seen) >= _MAX_FILES or len(relative) > 512 or relative.casefold() in seen:
            raise _SkillError('too many files (max 256), long paths or case-insensitive duplicates')
        seen.add(relative.casefold())
        mode = entry.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise _SkillError('skills may only contain regular files and directories, not links')
        with entry.open('rb') as stream:
            remaining = _add(files, relative, stream, remaining, mode)
    return files


def _bundle(source: Path) -> tuple[str, dict[str, _SkillFile]]:
    # Never extract paths from a ZIP. Validate a bounded, data-only snapshot first.
    if not source.is_file() or source.stat().st_size > _MAX_BYTES * 2:
        raise _SkillError('expected a local skill directory or ZIP (max 16 MiB)')
    files: dict[str, _SkillFile] = {}
    remaining = _MAX_BYTES
    seen: set[str] = set()
    root = ''
    with zipfile.ZipFile(source) as archive:
        if len(archive.infolist()) > _MAX_FILES:
            raise _SkillError('skill bundle exceeds 256 entries')
        for item in archive.infolist():
            path = item.orig_filename.removesuffix('/')
            parts = path.split('/')
            for part in parts:
                _check_part(part)
            root = root or _name(parts[0])
            relative = '/'.join(parts[1:])
            mode = item.external_attr >> 16
            kind = stat.S_IFMT(mode)
            if (parts[0] != root or path.casefold() in seen or len(relative) > 512
                    or item.flag_bits & 1 or item.file_size > remaining
                    or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    or kind not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG)):
                raise _SkillError('unsafe ZIP: use one skill directory, unique regular files, max 8 MiB')
            seen.add(path.casefold())
            if not item.is_dir():
                if not relative:
                    raise _SkillError('expected a ZIP containing <name>/SKILL.md')
                with archive.open(item) as stream:
                    remaining = _add(files, relative, stream, remaining, mode)
    return root, files


def _snapshot(source: Path) -> tuple[str, dict[str, _SkillFile]]:
    from .builtin.skills_index import split_frontmatter

    if source.is_symlink():
        raise _SkillError('use a local skill directory or ZIP, not a link')
    directory = source.is_dir()
    fallback, files = (source.resolve().name, _directory(source)) if directory else _bundle(source)
    if 'SKILL.md' not in files or len(files['SKILL.md'].content) > 256 * 1024:
        raise _SkillError('skill needs a UTF-8 SKILL.md (max 256 KiB)')
    try:
        text = files['SKILL.md'].content.decode('utf-8-sig').replace('\r\n', '\n')
        data, body = split_frontmatter(text, strict=True)
    except ValueError:
        raise _SkillError('invalid SKILL.md; check UTF-8 and YAML frontmatter') from None
    name = _name(data.get('name', fallback))
    if not directory and name != fallback:
        raise _SkillError('skill name does not match the ZIP root')
    if not body.strip() or not isinstance(data.get('description', ''), str):
        raise _SkillError('expected a nonempty skill body and a text description')
    error = compatibility_error(data)
    if error:
        raise _SkillError(error)
    return name, files


def _managed(dest: Path) -> None:
    marker = dest / _INSTALLED
    if (not dest.is_dir() or marker.is_symlink() or not marker.is_file()
            or marker.stat().st_size != 0):
        raise _SkillError('not an installed skill; refusing to overwrite or remove an unmanaged directory')


def _replace_tree(new: Path, dest: Path) -> None:
    """Swap whole directories atomically where supported by the host OS."""
    if sys.platform in ('darwin', 'linux'):
        import ctypes
        import errno

        # Python exposes rename, but not its directory-exchange flags. The old
        # tree ends up in the private staging directory for automatic cleanup.
        libc = ctypes.CDLL(None, use_errno=True)
        src, dst = os.fsencode(new), os.fsencode(dest)
        if sys.platform == 'darwin' and hasattr(libc, 'renamex_np'):
            status = libc.renamex_np(src, dst, 2)  # RENAME_SWAP
        elif sys.platform == 'linux' and hasattr(libc, 'renameat2'):
            status = libc.renameat2(-100, src, -100, dst, 2)  # AT_FDCWD, RENAME_EXCHANGE
        else:
            status = None
        if status == 0:
            return
        if status is not None:
            error = ctypes.get_errno()
            if error not in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP):
                raise OSError(error, os.strerror(error))

    # Filesystems without exchange support: never expose partially copied files.
    # Keep the backup outside automatic cleanup until publication succeeds.
    backup = Path(tempfile.mkdtemp(prefix='.previous-', dir=dest.parent))
    try:
        dest.rename(backup / 'old')
        try:
            new.rename(dest)
        except BaseException:
            (backup / 'old').rename(dest)
            raise
        (backup / 'old').rename(new)
    finally:
        if not (backup / 'old').exists():
            backup.rmdir()


def _publish(home: Path, source: Path, *, update: bool, expected: str | None) -> str:
    name, files = _snapshot(source)
    if expected is not None and name != expected:
        raise _SkillError('update name does not match source skill')
    with _mutation_lock(home, create=not update) as root:
        dest = _target(root, name)
        if update:
            _managed(dest)
        elif dest.exists():
            raise _SkillError('skill already exists; use skills update for an installed skill')
        # Stage beside the destination so a rename never crosses filesystems.
        # Hidden scratch trees stay outside discovery during rollback and cleanup.
        with tempfile.TemporaryDirectory(prefix='.skill-', dir=root) as temp:
            new = Path(temp) / 'new'
            new.mkdir()
            for path, asset in files.items():
                target = new / path
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open('xb') as out:
                    out.write(asset.content)
                    if os.name == 'posix' and asset.executable:
                        mode = stat.S_IMODE(os.fstat(out.fileno()).st_mode)
                        os.fchmod(out.fileno(), mode | asset.executable)
            (new / _INSTALLED).touch(exist_ok=False)
            if update:
                if (dest / _DISABLED).exists():
                    (new / _DISABLED).touch()
                _replace_tree(new, dest)
            else:
                new.rename(dest)
    return name


def _home() -> Path:
    import yaml
    from zero_agent.core.config import default_config_path

    try:
        # Resolve only the extension setting. Offline operations must not need
        # API keys for unrelated LLM backends in the same configuration.
        path = default_config_path()
        data = yaml.safe_load(path.read_text(encoding='utf-8')) if path.is_file() else {}
        extensions = (data or {}).get('extensions') or {}
        return Path(extensions.get('home') or '~/.zeroagent').expanduser()
    except (yaml.YAMLError, OSError, ValueError, AttributeError, TypeError, RuntimeError):
        raise _SkillError('cannot load configuration; check ZA_CONFIG_PATH and extensions.home') from None


def main(argv: list[str]) -> int:
    """Run the standalone `zero-agent skills` commands without starting an agent."""
    parser = argparse.ArgumentParser(prog='zero-agent skills')
    commands = parser.add_subparsers(required=True, dest='action')
    commands.add_parser('list').add_argument('--json', action='store_true')
    for action in ('enable', 'disable', 'remove'):
        commands.add_parser(action).add_argument('name')
    for action in ('install', 'update', 'package'):
        command = commands.add_parser(action)
        if action == 'update':
            command.add_argument('name', nargs='?', help='require this exact skill name')
        command.add_argument('source', type=Path, help='skill directory or ZIP bundle')
        if action == 'package':
            command.add_argument('output', type=Path, help='new ZIP file')
    try:
        args = parser.parse_args(argv)
        action = args.action
        if action == 'package':
            name, files = _snapshot(args.source.expanduser())
            with zipfile.ZipFile(args.output.expanduser(), 'x') as archive:
                for path in sorted(files):
                    asset = files[path]
                    entry = zipfile.ZipInfo(f'{name}/{path}')
                    entry.create_system = 3  # Unix mode bits are portable ZIP metadata.
                    entry.external_attr = (stat.S_IFREG | 0o600 | asset.executable) << 16
                    archive.writestr(entry, asset.content, compress_type=zipfile.ZIP_DEFLATED)
        elif action == 'list':
            rows = inventory(_home())
            if args.json:
                print(json.dumps(rows, ensure_ascii=False))
            else:
                for row in rows:
                    print(row['name'], row['version'] or '-',
                          'enabled' if row['enabled'] else 'disabled',
                          'compatible' if row['compatible'] else 'incompatible')
            return 0
        elif action in ('install', 'update'):
            name = _publish(_home(), args.source.expanduser(), update=action == 'update',
                            expected=getattr(args, 'name', None))
        else:
            home, name = _home(), args.name
            if action == 'remove':
                with _mutation_lock(home) as root:
                    dest = _target(root, name)
                    _managed(dest)
                    with tempfile.TemporaryDirectory(prefix='.skill-', dir=root) as temp:
                        dest.rename(Path(temp) / 'removed')
            else:
                set_enabled(home, name, action == 'enable')
        print(f'{action}: {name}')
        return 0
    except SystemExit as exc:
        return int(exc.code or 0)
    except _SkillError as exc:
        print(f'skills: {exc}', file=sys.stderr)
    except (zipfile.BadZipFile, zlib.error, EOFError, ValueError, RuntimeError):
        print('skills: invalid source; check ZIP integrity, encoding and filenames', file=sys.stderr)
    except OSError as exc:
        print(f'skills: check paths and permissions ({exc.strerror})', file=sys.stderr)
    return 1
