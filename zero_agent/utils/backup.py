"""Portable local state archives. Never extract ZIP paths into the live tree."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import unicodedata
import sys
import tempfile
import time
import zipfile
import zlib
from contextlib import ExitStack, closing
from pathlib import Path, PurePosixPath, PureWindowsPath

import yaml

from zero_agent.core.config import (
    STORAGE_PATH_ENV,
    AgentConfig,
    default_config_path,
    normalize_permission_mode,
    project_root,
    storage_config,
)
from zero_agent.core.exceptions import ConfigError
from zero_agent.memory.journal import has_pending_edits
from zero_agent.memory.preferences import PreferenceStore
from zero_agent.reflect.scheduler_state import decision_path, delivery_decision_lock, read_ledger
from zero_agent.utils.service import ServiceError, offline


class _ArchiveError(Exception):
    """User-facing failure without any file contents or exception details."""


# Use the same allowlist in both directions. Never copy extension credentials,
# locks, service logs, arbitrary workspaces or SQLite journal sidecars.
_MEMORY = r'(?:user_profile\.md|global_mem(?:_insight)?\.txt|preferences\.db|sops/.+\.md|L4_raw_sessions/.+\.(?:txt|zip))'
_SESSIONS = r'(?:sessions\.sqlite3|model_responses[^/]*\.txt|checkpoints/[^/]+\.json)'
_MEMBERS = re.compile(
    rf'config\.yaml|memory/{_MEMORY}|sessions/{_SESSIONS}'
    rf'|sessions/channels/[a-f0-9]{{64}}/(?:sessions\.sqlite3|[a-f0-9]{{32}}/(?:memory/{_MEMORY}|sessions/{_SESSIONS}))'
    r'|scheduler/(?:\.state\.json|[^./][^/]*\.json|done/[^/]+\.md|replies/[^/]+\.json'
    r'|children/(?:[^/]+\.jsonl|[a-f0-9]{64}/events\.jsonl)|decisions/[a-f0-9]{64})'
)
_MAX_FILES = 50000
_MAX_BYTES = 8 * 1024**3
_DESKTOP_DB = 'sessions/sessions.sqlite3'
_STORAGE_KEYS = (*STORAGE_PATH_ENV, 'log_dir')
_CHANNEL_SCOPE = re.compile(r'sessions/channels/[a-f0-9]{64}/[a-f0-9]{32}')
_CHECKPOINT = re.compile(r'(?:(?P<channel>' + _CHANNEL_SCOPE.pattern + r')/)?sessions/checkpoints/[^/]+\.json')
_PREFERENCES = 'preferences.db'
_LEDGER_NAMES = ('scheduler/.state.json', 'scheduler/state.json')
_DECISIONS = 'scheduler/decisions/'


def _read_config(path: Path) -> dict:
    with path.open(encoding='utf-8') as stream:
        data = yaml.safe_load(stream)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise _ArchiveError('Configuration must be a YAML mapping.')
    return data


def _section(data: dict, name: str) -> dict:
    section = data.get(name)
    return section if isinstance(section, dict) else {}


def _roots(config: AgentConfig) -> dict[str, Path]:
    scheduler = Path(os.getenv('ZA_SCHED_TASKS_DIR') or project_root() / 'sche_tasks').expanduser()
    roots = {'memory': Path(config.memory_dir).absolute(), 'sessions': Path(config.sessions_dir).absolute(),
             'scheduler': scheduler.absolute()}
    if any(root.is_symlink() for root in roots.values()):
        raise _ArchiveError('Data directories must not be symlinks.')
    if any('mcp-oauth' in (part.casefold() for part in root.resolve().parts) for root in roots.values()):
        raise _ArchiveError('Credential storage cannot be used as a data directory.')
    return roots


def _local_permission(current: dict | None) -> object:
    if current is None:
        return os.getenv('ZA_PERMISSION_MODE') or None
    return _section(current, 'permissions').get('mode')


def _public(data: dict) -> dict:
    # An allowlist, not key-name redaction: even URLs, proxy strings, headers
    # and opaque provider settings can embed credentials.
    fields = ('language', 'verbose', 'incremental_output', 'default_backend', 'max_turns',
              'enable_worldline', 'peer_hint')
    backend = ('provider', 'model', 'context_window', 'context_budget_tokens', 'max_tokens',
               'temperature', 'api_mode', 'tool_protocol', 'stream', 'vision', 'reasoning_effort')

    def select(source, allowed):
        return {k: v for k, v in source.items() if k in allowed and type(v) in (str, bool, int, float)}

    result = select(data, fields)
    mode = _local_permission(data)
    if mode is not None:
        result['permissions'] = {'mode': normalize_permission_mode(mode)}
    if 'llm_backends' in data:
        result['llm_backends'] = {k: select(v, backend) for k, v in data['llm_backends'].items()}
    return result


def _validate_name(name: str) -> None:
    if (not _MEMBERS.fullmatch(name) or re.search(r'[:\\\x00-\x1f]', name)
            or any(not part or part.endswith(('.', ' ')) or part == 'mcp-oauth'
                   or PureWindowsPath(part).is_reserved() for part in name.split('/'))):
        raise _ArchiveError('Unexpected or unsafe archive path.')


def _memory_scope(name: str) -> str | None:
    if name.startswith('memory/'):
        return 'memory'
    parts = name.split('/', 5)
    if len(parts) == 6 and parts[4] == 'memory' and _CHANNEL_SCOPE.fullmatch('/'.join(parts[:4])):
        return '/'.join(parts[:5])
    return None


def _lock_memory(root: Path, stack: ExitStack, locked: set[Path]) -> None:
    root = root.resolve()
    if root not in locked:
        stack.enter_context(PreferenceStore(str(root / _PREFERENCES)).file_lock())
        locked.add(root)


def _backup_memory_locks(roots: dict[str, Path], stack: ExitStack) -> set[str]:
    locked = set()
    directories: set[Path] = set()
    if roots['memory'].is_dir():
        _lock_memory(roots['memory'], stack, directories)
        locked.add('memory')
    sessions = roots['sessions'].resolve()
    for root in sorted(sessions.glob('channels/*/*/memory')):
        scope = f'sessions/{root.parent.relative_to(sessions).as_posix()}'
        if _CHANNEL_SCOPE.fullmatch(scope) and root.is_dir() and root.resolve() == root:
            _lock_memory(root, stack, directories)
            locked.add(f'{scope}/memory')
    return locked


def _require_settled_memory(db: sqlite3.Connection) -> None:
    if has_pending_edits(db):
        raise _ArchiveError('Pending memory edit. Recover the original memory before backing up or restoring.')


def _sources(roots: dict[str, Path], config: Path, has_config: bool):
    if has_config:
        yield 'config.yaml', config
    for group, root in roots.items():
        if group == 'scheduler' and (root / 'decisions').is_symlink():
            raise _ArchiveError('Use a regular scheduler decisions directory.')
        if not root.exists():
            continue
        for directory, dirs, files in os.walk(root, onerror=_walk_error):
            base = Path(directory)
            dirs[:] = [d for d in dirs if d != 'mcp-oauth' and not (base / d).is_symlink()]
            for filename in files:
                source = base / filename
                name = f'{group}/{source.relative_to(root).as_posix()}'
                if not _MEMBERS.fullmatch(name):
                    continue
                _validate_name(name)
                if (source.is_symlink() or not source.is_file() or source.stat().st_nlink != 1
                        or source.resolve() == config.resolve()):
                    raise _ArchiveError('Unsafe source: use distinct regular data files, not links.')
                yield name, source


def _walk_error(error):
    raise error


def _snapshot(source: Path, dest: Path) -> None:
    # backup() sees committed WAL pages; copying only the main file loses them.
    def progress(status, remaining, total):
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise _ArchiveError('Database in use. Stop Web2, channels and other writers first.')

    for suffix in ('-wal', '-shm', '-journal'):
        sidecar = Path(str(source) + suffix)
        if sidecar.is_symlink() or (sidecar.exists() and sidecar.stat().st_nlink != 1):
            raise _ArchiveError('Unsafe linked SQLite sidecar.')
    # A read-only connection can create empty WAL/SHM files but cannot
    # retire them on close. Let SQLite perform last-writer cleanup when
    # permitted; never unlink sidecars that may belong to a live writer.
    mode = 'rw' if os.access(source, os.W_OK) else 'ro'
    with closing(sqlite3.connect(source.as_uri() + f'?mode={mode}', uri=True)) as db, \
            closing(sqlite3.connect(dest)) as out:
        db.backup(out, progress=progress)


def _copy(src, out) -> str:
    digest = hashlib.sha256()
    while block := src.read(1024 * 1024):
        digest.update(block)
        out.write(block)
    return digest.hexdigest()


def _create(archive: Path, config_path: Path, current: dict | None, config: AgentConfig, secrets: bool) -> None:
    if archive.exists() or archive.is_symlink():
        raise _ArchiveError('Archive already exists; choose a new path.')
    roots = _roots(config)
    archive.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    hashes = {}
    mode = normalize_permission_mode(_local_permission(current))
    total = 0
    with tempfile.TemporaryDirectory(dir=archive.parent) as tmp, ExitStack() as locks:
        locked = _backup_memory_locks(roots, locks)
        output = Path(tmp) / 'archive.zip'
        with zipfile.ZipFile(output, 'x', zipfile.ZIP_DEFLATED) as z:
            for name, src in _sources(roots, config_path, current is not None):
                scope = _memory_scope(name)
                if scope is not None and scope not in locked:
                    raise _ArchiveError('Memory directory changed during backup. Stop writers and retry.')
                if name == 'config.yaml' and not secrets:
                    public = _public(current)
                    public['permissions'] = {'mode': mode}
                    src = Path(tmp) / 'config.yaml'
                    src.write_text(yaml.safe_dump(public, allow_unicode=True), encoding='utf-8')
                elif name.endswith(('.db', '.sqlite3')):
                    snapshot = Path(tmp) / 'snapshot'
                    _snapshot(src, snapshot)
                    if src.name == _PREFERENCES:
                        with closing(sqlite3.connect(snapshot.absolute().as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                            _require_settled_memory(db)
                    src = snapshot
                elif name.startswith(_DECISIONS):
                    _read_decision(src)
                total += src.stat().st_size
                if total > _MAX_BYTES or len(hashes) >= _MAX_FILES:
                    raise _ArchiveError('Backup exceeds limit (8 GiB / 50,000 files).')
                with src.open('rb') as data, z.open(name, 'w', force_zip64=True) as member:
                    hashes[name] = _copy(data, member)
                if src.parent == Path(tmp):
                    src.unlink()
            if not hashes:
                raise _ArchiveError('No configured state to back up. Check ZA_CONFIG_PATH.')
            manifest = {'version': 2, 'secrets': secrets, 'sha256': hashes}
            if current is None:
                manifest['permission_mode'] = mode
            if _DESKTOP_DB in hashes or any(_CHECKPOINT.fullmatch(name) for name in hashes):
                manifest['workspace'] = str(Path(config.workspace_dir).expanduser().resolve())
            z.writestr('manifest.json', json.dumps(manifest))
        output.chmod(0o600)
        os.link(output, archive)  # exclusive, atomic publish; never replace a previous backup
    print(f'Created {archive} ({len(hashes)} files). Keep private: raw data is not encrypted.')


def _destination(name: str, roots: dict[str, Path], config_path: Path) -> Path:
    if name == 'config.yaml':
        path = config_path
    else:
        group, relative = name.split('/', 1)
        root = roots[group]
        path = root / relative
        if root.is_symlink() or path.resolve() != root.resolve() / relative:
            raise _ArchiveError('Unsafe destination: remove links from the restore path.')
        if path.resolve() == config_path.resolve():
            raise _ArchiveError('Configuration and data destinations must be distinct.')
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise _ArchiveError('Destination must be a regular file, not a directory or link.')
    if name.endswith(('.db', '.sqlite3')):
        for suffix in ('-wal', '-shm', '-journal'):
            if os.path.lexists(str(path) + suffix):
                raise _ArchiveError('Database sidecars present. Close other writers and checkpoint first.')
    return path


def _merge_config(incoming: dict, current: dict | None, config: AgentConfig, secrets: bool,
                  warnings: list[str]) -> dict:
    local = current or {}
    local_mode = _local_permission(current)
    incoming_mode = _local_permission(incoming)
    permissions = _section(incoming if secrets else local, 'permissions')
    if secrets:
        merged = incoming
        # Storage locations belong to the recipient, including extensions home.
        for key in _STORAGE_KEYS:
            merged.pop(key, None)
            if key in local:
                merged[key] = local[key]
        extensions = _section(merged, 'extensions')
        extensions.pop('home', None)
        if config.extensions_home:
            extensions['home'] = config.extensions_home
        if extensions:
            merged['extensions'] = extensions
    else:
        if _public(incoming) != incoming:
            raise _ArchiveError('Unexpected private or unknown config fields in public archive.')
        merged = local
        for name, public in incoming.pop('llm_backends', {}).items():
            profile = merged.setdefault('llm_backends', {}).setdefault(name, {'api_key': '', 'api_base': ''})
            profile.update(public)
        merged.update(incoming)
    if current is None:
        # Once YAML exists, runtime stops using storage overrides from the environment.
        for key, env in STORAGE_PATH_ENV.items():
            if env in os.environ:
                merged[key] = getattr(config, key)

    default_mode = 'full' if secrets else 'ask'
    if local_mode is not None:
        default_mode = normalize_permission_mode(local_mode)
    mode = normalize_permission_mode(incoming_mode, default=default_mode)
    if default_mode == 'ask' and local_mode is not None and mode == 'full':
        mode = 'ask'
        warnings.append('Keeping the current ask approval policy.')
    merged['permissions'] = {**permissions, 'mode': mode}
    return merged


def _check_live_memory(scopes: set[str], roots: dict[str, Path], config_path: Path,
                       locks: ExitStack | None) -> None:
    directories: set[Path] = set()
    for scope in sorted(scopes):
        path = _destination(f'{scope}/{_PREFERENCES}', roots, config_path)
        if locks is not None and path.parent.is_dir():
            _lock_memory(path.parent, locks, directories)
            path = _destination(f'{scope}/{_PREFERENCES}', roots, config_path)
        if path.is_file():
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
                _require_settled_memory(db)


def _read_decision(path: Path) -> bytes:
    with path.open('rb') as stream:
        decision = stream.read(7)
    if decision not in (b'sent', b'unsent'):
        raise _ArchiveError('Invalid scheduler delivery decision.')
    return decision


def _validate_data(name: str, path: Path) -> None:
    if name.endswith(('.db', '.sqlite3')):
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)) as db:
            if not path.stat().st_size or db.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise _ArchiveError('Invalid SQLite data in archive.')
            if name.endswith('/' + _PREFERENCES):
                _require_settled_memory(db)
    elif name == 'scheduler/.state.json':
        if read_ledger(path) is None:
            raise _ArchiveError('Invalid scheduler ledger; refusing to risk replaying tasks.')
    elif name.endswith('.json'):
        if not isinstance(json.loads(path.read_bytes()), dict):
            raise _ArchiveError('Invalid task or session data in archive.')


def _check_scheduler(staged: dict[str, Path], roots: dict[str, Path], config_path: Path) -> None:
    canonical, legacy = _LEDGER_NAMES
    queued = {name for name in staged if name.startswith(_DECISIONS)}
    if not queued and not any(name in staged for name in _LEDGER_NAMES):
        return
    live = {name: _destination(name, roots, config_path) for name in _LEDGER_NAMES}
    live_canonical, live_legacy = (read_ledger(live[name]) for name in _LEDGER_NAMES)
    if live_canonical is None and live[canonical].exists():
        raise _ArchiveError('Invalid live scheduler ledger. Cannot verify scheduler history.')
    archived_canonical = read_ledger(staged[canonical]) if canonical in staged else None
    archived_legacy = read_ledger(staged[legacy]) if legacy in staged else None
    if archived_legacy is not None:
        effective_canonical = archived_canonical if canonical in staged else live_canonical
        if effective_canonical is not None and archived_legacy != effective_canonical:
            raise _ArchiveError('Legacy scheduler ledger conflicts with the effective .state.json ledger.')
    if legacy in staged and archived_legacy is None and live_legacy is not None:
        if live_canonical is None and archived_canonical is None:
            raise _ArchiveError('Restore would replace the effective legacy scheduler ledger with a task.')

    before = live_canonical or live_legacy or {'tasks': {}}
    archived = archived_canonical or archived_legacy
    after = archived or before
    if queued and archived is None:
        raise _ArchiveError('Archived scheduler delivery decisions require their matching scheduler ledger.')
    if archived is None:
        return
    _check_delivery_history(before, after, queued, roots, config_path)

    root = roots['scheduler']
    retained = {path.stem for path in root.glob('*.json') if not path.name.startswith('.')
                and path.is_file() and f'scheduler/{path.name}' not in staged}
    if live_legacy is not None:
        retained.discard('state')
    conflicts = {task for task in retained if before['tasks'].get(task) != after['tasks'].get(task)}
    previous_runs, restored_runs = before.get('runs', {}), after.get('runs', {})
    for runs, other in ((previous_runs, restored_runs), (restored_runs, previous_runs)):
        for run_id, run in runs.items():
            if run.get('name') in retained and run != other.get(run_id):
                conflicts.add(run['name'])
    if conflicts:
        names = ', '.join(ascii(task) for task in sorted(conflicts)[:10])
        extra = f' and {len(conflicts) - 10} more' if len(conflicts) > 10 else ''
        raise _ArchiveError(f'Restore would replace scheduler history for retained tasks: {names}{extra}.')


def _check_delivery_history(before: dict, after: dict, queued: set[str],
                            roots: dict[str, Path], config_path: Path) -> None:
    live_runs, archived_runs = before.get('runs', {}), after.get('runs', {})
    not_matched = queued.copy()
    actionable = {'pending', 'retry', 'sending', 'unknown'}
    for run_id, archived in archived_runs.items():
        attempts, status = archived.get('delivery_attempts'), archived.get('delivery_status')
        live = live_runs.get(run_id)
        decision = None
        if status in {'unknown', 'sending'} and type(attempts) is int and attempts > 0:
            if archived.get('run_id') != run_id:
                raise _ArchiveError('Invalid scheduler delivery run identity.')
            path = decision_path(roots['scheduler'], archived)
            name = f'{_DECISIONS}{path.name}'
            if status == 'unknown' and name in queued:
                not_matched.discard(name)
                decision = name
            elif _destination(name, roots, config_path).exists():
                decision = name
        if live is not None:
            live_attempts, live_status = live.get('delivery_attempts'), live.get('delivery_status')
            later = type(live_attempts) is int and type(attempts) is int and live_attempts > attempts
            changed = status != live_status and not (
                decision is None and {status, live_status} == {'sending', 'unknown'}
            )
            if status in actionable and (later or changed):
                raise _ArchiveError('Restore would reopen a scheduler delivery already handled by the receiver.')
    if not_matched:
        raise _ArchiveError('Archived scheduler delivery decision has no matching uncertain attempt.')


def _archive_workspace(value: object) -> str:
    # Validate using the producer's path syntax without resolving an archive path
    # against the receiving filesystem. Only the exact recorded default is rebased.
    if not isinstance(value, str) or '\x00' in value:
        raise _ArchiveError('Invalid source workspace in backup manifest.')
    path = PurePosixPath(value) if value.startswith('/') else PureWindowsPath(value)
    if not path.is_absolute() or '..' in path.parts or str(path) != value:
        raise _ArchiveError('Invalid source workspace in backup manifest.')
    return value


def _producer_path(value: str) -> PurePosixPath | PureWindowsPath:
    windows = PureWindowsPath(value)
    return windows if windows.is_absolute() else PurePosixPath(value)


def _workspace_child(root: Path, parts: tuple[str, ...]) -> Path:
    if any(part == '..' or Path(part).parts != (part,) for part in parts):
        raise _ArchiveError('Invalid restored plan location.')
    target = root.joinpath(*parts)
    if not target.is_relative_to(root) or target.resolve() != target:
        raise _ArchiveError(f'Unsafe destination for restored plan at {ascii(str(target))}.')
    return target


def _plan_cwd(cwd: object, source: str | None, workspace: Path) -> Path:
    if not cwd:
        return workspace
    if not isinstance(cwd, str) or '\x00' in cwd:
        raise _ArchiveError('Invalid restored plan working directory.')
    source_path = _producer_path(source) if source else None
    recorded = _producer_path(cwd)
    if source_path is not None and recorded.is_relative_to(source_path):
        base = _workspace_child(workspace, recorded.relative_to(source_path).parts)
    else:
        base = Path(cwd)
        if not base.is_absolute() or (source_path is None and not base.is_relative_to(workspace)):
            raise _ArchiveError('Restored plan working directory is unavailable in the receiving workspace.')
        if base.resolve() != base:
            raise _ArchiveError('Unsafe destination for the restored plan working directory.')
    if not base.is_dir():
        raise _ArchiveError(f'Restored plan working directory is unavailable at {ascii(str(base))}.')
    return base


def _rebase_plan(value: object, source: str | None, workspace: Path, cwd: Path) -> str:
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise _ArchiveError('Invalid restored plan path.')
    source_path = _producer_path(source) if source else None
    reference = _producer_path(value)
    if isinstance(source_path, PureWindowsPath) and not reference.is_absolute():
        reference = PureWindowsPath(value)
    if '..' in reference.parts:
        raise _ArchiveError('Invalid restored plan path.')
    if source_path is not None and reference.is_relative_to(source_path):
        target = _workspace_child(workspace, reference.relative_to(source_path).parts)
    elif reference.is_absolute() and (local := Path(value)).is_relative_to(cwd):
        target = _workspace_child(cwd, local.relative_to(cwd).parts)
    elif not reference.anchor:
        target = _workspace_child(cwd, reference.parts)
    else:
        raise _ArchiveError('Restored plan location is unavailable in the receiving workspace.')
    if not target.is_file():
        raise _ArchiveError(f'Restored plan is unavailable at {ascii(str(target))}. Copy the plan there and retry.')
    return str(target)


def _rebase_checkpoint(path: Path, source: str | None, workspace: Path,
                       channel_workspace: Path | None) -> None:
    data = json.loads(path.read_bytes())
    handler, pending = _section(data, 'handler'), _section(data, 'pending')
    cwd = data.get('cwd')
    if channel_workspace is not None:
        workspace = channel_workspace
        source = None
    contracts = ((data, 'initial_mode'), (_section(handler, 'task_contract'), 'mode'),
                 (_section(pending, 'contract'), 'mode'))
    # Older checkpoint-only archives did not record a default workspace in
    # the manifest. The checkpoint's own cwd is the source of its plan.
    if source is None and cwd and (channel_workspace is not None or any(item.get('plan_path') for item, _ in contracts)):
        source = _archive_workspace(cwd)
    changed = False
    base = None
    for contract, mode_key in contracts:
        old = contract.get('plan_path')
        if not old:
            if contract.get(mode_key) in ('plan', 'executing'):
                raise _ArchiveError('Restored checkpoint plan path is unavailable.')
            continue
        if base is None:
            base = _plan_cwd(cwd, source, workspace)
        new = _rebase_plan(old, source, workspace, base)
        if new != old:
            contract['plan_path'] = new
            changed = True
    if base is not None and cwd and str(base) != cwd:
        data['cwd'] = str(base)
        changed = True
    elif source is not None and cwd == source and cwd != str(workspace):
        data['cwd'] = str(workspace)
        changed = True
    if changed:
        path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def _rebase_sessions(path: Path, source: str | None, workspace: Path, warnings: list[str]) -> bool:
    with closing(sqlite3.connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sessions'").fetchone():
            return False
        columns = {row[1] for row in db.execute('PRAGMA table_info(sessions)')}
        if 'cwd' not in columns:
            return False
        defaults, fallback, total = db.execute(
            "SELECT count(CASE WHEN cwd COLLATE BINARY = ? THEN 1 END), "
            "count(CASE WHEN cwd = '' THEN 1 END), count(*) FROM sessions", (source,)
        ).fetchone()
        if 'plan_path' in columns:
            if 'plan_status' in columns:
                plans = db.execute(
                    "SELECT id, cwd, plan_path FROM sessions WHERE plan_status IN ('planning', 'ready', 'executing')"
                )
            else:
                plans = db.execute("SELECT id, cwd, plan_path FROM sessions WHERE plan_path != ''")
            for sid, cwd, old in plans:
                base = _plan_cwd(cwd, source, workspace)
                new = _rebase_plan(old, source, workspace, base)
                new_cwd = str(base) if cwd else cwd
                if old != new or new_cwd != cwd:
                    db.execute('UPDATE sessions SET cwd = ?, plan_path = ? WHERE id = ?', (new_cwd, new, sid))
        if defaults and source != str(workspace):
            db.execute('UPDATE sessions SET cwd = ? WHERE cwd COLLATE BINARY = ?', (str(workspace), source))
            warnings.append(f'Rebased the default working directory for {defaults} session(s).')
        db.commit()
        db.execute('PRAGMA journal_mode=DELETE')
    if custom := total - defaults - fallback:
        if source is None:
            warnings.append(f'Backup has no source workspace. Review working directories for {custom} session(s).')
        else:
            warnings.append(f'Review custom working directories for {custom} session(s) before resuming.')
    return bool(defaults or fallback)


def _stage(archive: Path, config_path: Path, current: dict | None, config: AgentConfig,
           tmp: Path, secrets: bool, locks: ExitStack | None
           ) -> tuple[dict[Path, Path], list[str], Path | None, dict[str, Path]]:
    # All decompression goes into a private directory with generated names.
    # Neither the manifest nor an archive member is a trusted filesystem path.
    plan = {}
    destinations = set()
    staged = {}
    warnings = []
    workspace_dir = None
    with zipfile.ZipFile(archive) as z:
        files = z.infolist()
        names = set(z.namelist())
        if (len(names) != len(files) or 'manifest.json' not in names or len(files) < 2
                or len(files) > _MAX_FILES + 1 or z.getinfo('manifest.json').file_size > 16 * 1024**2):
            raise _ArchiveError('Missing, duplicate or excessive archive entries.')
        for info in files:
            if (info.orig_filename != info.filename or info.flag_bits & 1
                    or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)):
                raise _ArchiveError('Encrypted, linked or special archive entries are not allowed.')
        manifest = json.loads(z.read('manifest.json'))
        hashes = manifest['sha256']
        version = manifest['version']
        if (type(version) is not int or version not in (1, 2) or type(manifest['secrets']) is not bool
                or not isinstance(hashes, dict) or hashes.keys() != names - {'manifest.json'}):
            raise _ArchiveError('Unsupported or incomplete backup manifest.')
        if manifest['secrets'] and not secrets:
            raise _ArchiveError('Contains private configuration; restore with --include-secrets to accept.')
        if sum(z.getinfo(name).file_size for name in hashes) > _MAX_BYTES:
            raise _ArchiveError('Archive expands beyond 8 GiB.')
        source_workspace = None
        if version == 2 and ('workspace' in manifest or _DESKTOP_DB in hashes):
            source_workspace = _archive_workspace(manifest.get('workspace'))
        if 'config.yaml' not in hashes:
            mode = manifest.get('permission_mode') if version == 2 else 'ask'
            if mode not in ('ask', 'full'):
                raise _ArchiveError('Invalid approval policy in backup manifest.')
            if mode == 'ask' and normalize_permission_mode(_local_permission(current)) != 'ask':
                raise _ArchiveError('Restore requires ask approval. Configure permissions.mode or ZA_PERMISSION_MODE=ask.')

        def extract(name: str, src: Path) -> None:
            with z.open(name) as data, src.open('xb') as out:
                if _copy(data, out) != hashes[name]:
                    raise _ArchiveError('Backup checksum mismatch.')

        if 'config.yaml' in hashes:
            src = tmp / 'config'
            extract('config.yaml', src)
            try:
                merged = _merge_config(_read_config(src), current, config, manifest['secrets'], warnings)
                config = storage_config(merged, config_path)
                AgentConfig._from_dict(merged, resolve_credentials=False)
            except (ConfigError, ValueError, TypeError, AttributeError, KeyError, yaml.YAMLError):
                raise _ArchiveError('Invalid restored configuration structure.') from None
            src.write_text(yaml.safe_dump(merged, allow_unicode=True, sort_keys=False), encoding='utf-8')
            staged['config.yaml'] = src
        roots = _roots(config)
        workspace = Path(config.workspace_dir).expanduser().resolve()
        if (locks is not None and roots['scheduler'].is_dir()
                and any(name.startswith(_DECISIONS) or name in _LEDGER_NAMES for name in hashes)):
            _destination('scheduler/decisions/.lock', roots, config_path)
            locks.enter_context(delivery_decision_lock(roots['scheduler'].resolve()))
        archive_path = archive.resolve()
        for i, name in enumerate(hashes):
            _validate_name(name)
            dest = _destination(name, roots, config_path)
            resolved = dest.resolve()
            key = unicodedata.normalize('NFC', str(resolved)).casefold()
            if key in destinations or resolved == archive_path:
                raise _ArchiveError('Archive destinations collide.')
            destinations.add(key)
            if name == 'config.yaml':
                src = staged[name]
            else:
                src = tmp / str(i)
                extract(name, src)
                if name.startswith(_DECISIONS):
                    decision = _read_decision(src)
                    if dest.exists() and _read_decision(dest) != decision:
                        raise _ArchiveError('Restore would overwrite a different queued scheduler delivery decision.')
                else:
                    _validate_data(name, src)
                staged[name] = src
                if name == _DESKTOP_DB:
                    if _rebase_sessions(src, source_workspace, workspace, warnings):
                        if any(path.exists() and not path.is_dir() for path in (workspace, *workspace.parents)):
                            raise _ArchiveError('The restored default workspace must be a directory.')
                        workspace_dir = workspace
                elif checkpoint := _CHECKPOINT.fullmatch(name):
                    channel_workspace = None
                    if checkpoint['channel'] is not None:
                        relative = checkpoint['channel'].partition('/')[2]
                        channel_workspace = roots['sessions'].resolve() / relative / 'workspace'
                        if channel_workspace.resolve() != channel_workspace:
                            raise _ArchiveError('Unsafe destination for the restored channel workspace.')
                    _rebase_checkpoint(src, source_workspace, workspace, channel_workspace)
            plan[dest] = src
    _check_scheduler(staged, roots, config_path)
    scopes = {scope for name in staged if (scope := _memory_scope(name)) is not None}
    _check_live_memory(scopes, roots, config_path, locks)
    locations = {group: root.resolve() for group, root in roots.items()}
    locations['config'] = config_path.resolve()
    return plan, warnings, workspace_dir, locations


def _apply(plan: dict[Path, Path]) -> None:
    # Make a sibling staging area per directory so every replace (including
    # rollback) is atomic, even when configured roots span different disks.
    with ExitStack() as stack:
        directories = {}
        prepared, applied = [], []
        for i, (dest, src) in enumerate(plan.items()):
            parent = dest.parent
            if parent not in directories:
                parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                directories[parent] = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=parent)))
            new = directories[parent] / str(i)
            old = new.with_suffix('.old') if dest.exists() else None
            if old is not None:
                os.link(dest, old)
            shutil.move(src, new)
            new.chmod(0o600)
            prepared.append((dest, new, old))
        try:
            for dest, new, old in prepared:
                os.replace(new, dest)
                applied.append((dest, old))
        except BaseException:
            for dest, old in reversed(applied):
                if old is None:
                    dest.unlink()
                else:
                    os.replace(old, dest)
            raise


def _restore(archive: Path, config_path: Path, current: dict | None, config: AgentConfig, home: Path, args) -> None:
    if not archive.is_file() or archive.is_symlink():
        raise _ArchiveError('Provide an existing local backup file, not a symlink.')
    # Validate the live ledger under the same service lock used for replacement.
    with ExitStack() as stack:
        if args.apply:
            stack.enter_context(offline(home))
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        plan, warnings, workspace, locations = _stage(
            archive, config_path, current, config, tmp, args.include_secrets, stack if args.apply else None,
        )
        existing = sum(dest.exists() for dest in plan)
        print(f'Validated {len(plan)} files ({existing} replacements).')
        for label in ('config', 'memory', 'sessions', 'scheduler'):
            print(f'  {label}: {locations[label]}')
        for warning in warnings:
            print(warning)
        if not args.apply:
            print('Preview only. Stop Web2 and all writers, then pass --apply for a trusted archive.')
            return
        if workspace is not None:
            workspace.mkdir(parents=True, mode=0o700, exist_ok=True)
        _apply(plan)
    print('Restore complete. Review scheduler tasks and checkpoints before restarting.')


def main(argv: list[str]) -> int:
    warning = ('Unencrypted ZIP: memory, conversations, tasks and checkpoints may contain sensitive '
               'text. Config credentials are excluded by default. Stop writers for a consistent snapshot.')
    parser = argparse.ArgumentParser(prog='zero-agent backup', description='Local Web2 data archives.',
                                     epilog=warning)
    subs = parser.add_subparsers(dest='command', required=True)
    create = subs.add_parser('create', allow_abbrev=False,
                             help='Back up memory, sessions, scheduler and public settings',
                             description=warning)
    create.add_argument('archive', type=Path, nargs='?', help='New ZIP path (default: extension home/backups)')
    create.add_argument('--include-secrets', action='store_true', help='Include the full plaintext config')
    restore = subs.add_parser(
        'restore', allow_abbrev=False, help='Validate a trusted archive; --apply required to write',
        description='Preview by default. Only restore trusted archives: tasks and checkpoints may resume. '
                    'Stop Web2, channels and the scheduler first. Existing data directories are retained. '
                    'If the local configuration cannot be read, move it aside and preview again. '
                    'Restore into the default locations or recreate the local storage settings first.',
    )
    restore.add_argument('archive', type=Path, help='Local ZIP from zero-agent backup create')
    restore.add_argument('--apply', action='store_true', help='Merge into current paths, replacing matching files')
    restore.add_argument('--include-secrets', action='store_true', help='Accept private config, replacing credentials')
    args = parser.parse_args(argv)
    try:
        config_path = default_config_path()
        _destination('config.yaml', {}, config_path)
        try:
            current = _read_config(config_path) if config_path.is_file() else None
            config = storage_config(current, config_path)
        except (UnicodeError, ValueError, yaml.YAMLError, _ArchiveError):
            raise _ArchiveError('Cannot read local storage settings. Stop all writers and move the damaged '
                                'configuration aside before previewing a restore.') from None
        home = Path(config.extensions_home or '~/.zeroagent').expanduser()
        if args.command == 'restore':
            _restore(args.archive.expanduser(), config_path, current, config, home, args)
            return 0
        archive = args.archive or home / 'backups' / time.strftime('zeroagent-%Y%m%d-%H%M%S.zip')
        _create(archive.expanduser(), config_path, current, config, args.include_secrets)
    except (_ArchiveError, ServiceError) as exc:
        print(f'Backup: {exc}', file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            sqlite3.Error, yaml.YAMLError, zipfile.BadZipFile, zlib.error, EOFError, OverflowError):
        print('Backup failed. Check configuration, data integrity, free space and permissions.', file=sys.stderr)
        return 1
    return 0
