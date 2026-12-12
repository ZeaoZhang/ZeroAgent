"""POSIX user installation and explicit, atomic selection of verified venvs.

This module is also the source installer bootstrap: standard library only.
Venvs are built at their final paths (console scripts have absolute shebangs).
The launcher reads a single version pointer, never mutable project files.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import site
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from contextlib import contextmanager
from pathlib import Path


_EXPORT_PATH = 'export PATH="$root/$version/bin${PATH:+:$PATH}"\n'
_LAUNCHER = '''#!/bin/sh
set -eu
root="$HOME/.local/share/zero-agent"
IFS= read -r version < "$root/current"
case "$version" in ''|.*|*[!0-9.]*) exit 1;; esac
export ZA_CONFIG_PATH="${ZA_CONFIG_PATH:-$HOME/.zeroagent/config.yaml}"
export ZA_SCHED_TASKS_DIR="${ZA_SCHED_TASKS_DIR:-$HOME/.zeroagent/sche_tasks}"
export ZA_CHANNEL_SETTINGS_PATH="${ZA_CHANNEL_SETTINGS_PATH:-$HOME/.zeroagent/channel_settings.json}"
''' + _EXPORT_PATH + '''unset PYTHONHOME PYTHONPATH
if [ "$#" -eq 0 ] && [ -t 0 ] && [ ! -e "$ZA_CONFIG_PATH" ] && [ -z "${ZA_LLM_API_KEY:-}" ]; then
    set -- onboard
fi
exec "$root/$version/bin/zero-agent" "$@"
'''
_LEGACY_LAUNCHER = _LAUNCHER.replace(_EXPORT_PATH, "", 1).encode("utf-8")

_PINNED_MODULE = """
import runpy
import site
import sys

package_root, user_site, module = sys.argv[1:4]
del sys.argv[1:4]
if user_site:
    # Match normal site ordering: venv packages, then user packages, then
    # system packages. Only recreate the user site admitted by the parent.
    system_sites = site.getsitepackages([sys.base_prefix, sys.base_exec_prefix])
    insert_at = next((i for i, path in enumerate(sys.path) if path in system_sites), len(sys.path))
    previous_size = len(sys.path)
    site.addsitedir(user_site)
    added = sys.path[previous_size:]
    del sys.path[previous_size:]
    sys.path[insert_at:insert_at] = added
sys.path.insert(0, package_root)
runpy.run_module(module, run_name="__main__", alter_sys=True)
"""


def pinned_module_argv(module: str, *args: str) -> list[str]:
    """Relaunch this package with installed dependencies and an isolated import path."""
    user_site = os.path.abspath(site.getusersitepackages()) if site.ENABLE_USER_SITE else ""
    return [
        sys.executable, "-I", "-c", _PINNED_MODULE,
        str(Path(__file__).resolve().parents[2]),
        user_site if user_site in sys.path else "", module, *args,
    ]


# Run in the target interpreter, isolated from this checkout and user site.
_CHECK = '''
import sys
from importlib.metadata import version
from importlib.resources import files
from zero_agent.core.localization import PromptLocalizer, PROMPT_REPLY_LANGUAGE
from zero_agent.runners.cli import main
from zero_agent.utils import configure, upgrade
import aiohttp
if sys.argv[2] == "with-psutil":
    import psutil
if version("zero-agent") != sys.argv[1]:
    sys.exit(1)
for language in ("en", "zh"):
    PromptLocalizer(language).text(PROMPT_REPLY_LANGUAGE)
for asset in ("assets/locale/zh/LC_MESSAGES/zero_agent.mo", "assets/sys_prompt.txt",
              "frontends/desktop/static/index.html", "frontends/desktop/static/app.js"):
    if not files("zero_agent").joinpath(asset).is_file():
        sys.exit(1)
'''


class _Error(Exception):
    """Safe user-facing error, without subprocess output or supplied arguments."""


def _version(value: str) -> str:
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}", value):
        raise _Error("Specify an exact release version X.Y.Z.")
    return value


def _wheel_version(wheel: Path) -> str:
    match = re.fullmatch(r"zero_agent-([0-9.]+)-[^/]+\.whl", wheel.name)
    if not match or not wheel.is_file():
        raise _Error("Supply a trusted local zero_agent-X.Y.Z-*.whl file.")
    with zipfile.ZipFile(wheel) as archive:
        for lang in ("en", "zh"):
            if f"zero_agent/assets/locale/{lang}/LC_MESSAGES/zero_agent.mo" not in archive.NameToInfo:
                raise _Error("Missing prompt catalog; compile both languages before building the wheel.")
    return _version(match[1])


def _source_version(source: Path) -> str:
    if not shutil.which(os.environ.get("MSGFMT") or "msgfmt") or not shutil.which("bash"):
        raise _Error("Source installation requires Bash and GNU gettext (msgfmt), or use --wheel.")
    with (source / "pyproject.toml").open("rb") as stream:
        return _version(tomllib.load(stream)["project"]["version"])


def _run(cwd: Path, lock_fd: int, error: str, *command: str | Path) -> None:
    # In particular, ignore pip target/prefix/user settings and Python path overrides.
    env = {key: os.environ[key] for key in ("HOME", "PATH", "LANG", "MSGFMT") if key in os.environ}
    env["PIP_CONFIG_FILE"] = os.devnull
    # A child still building the venv must retain the lock if this CLI dies.
    try:
        subprocess.run(command, cwd=cwd, env=env, check=True, stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(lock_fd,))
    except (OSError, subprocess.CalledProcessError) as exc:
        raise _Error(error) from exc


def _prepare_source(source: Path, stage: Path, lock_fd: int) -> None:
    # Keep build metadata, generated .mo files and pip's build tree out of the checkout.
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copyfile(source / name, stage / name)
    shutil.copytree(source / "zero_agent", stage / "zero_agent",
                    ignore=shutil.ignore_patterns("__pycache__", "node_modules", "src-tauri", ".*", "*.mo"))
    (stage / "scripts").mkdir()
    script = "scripts/compile_prompt_catalogs.sh"
    shutil.copyfile(source / script, stage / script)
    _run(stage, lock_fd, "Cannot compile prompt catalogs; check GNU msgfmt and the .po files.", "bash", script)


def _verify(release: Path, lock_fd: int, *, require_psutil: bool) -> None:
    if not os.access(release / "bin/zero-agent", os.X_OK) or not (release / "pyvenv.cfg").is_file():
        raise _Error("Incomplete managed environment; check the release and Python venv support.")
    _run(release, lock_fd, "Release verification failed; check version, dependencies, catalogs and Web2 assets.",
         release / "bin/python", "-I", "-c", _CHECK, release.name,
         "with-psutil" if require_psutil else "legacy")


def _build(release: Path, source: Path | None, wheel: Path | None, lock_fd: int) -> None:
    with tempfile.TemporaryDirectory(dir=release.parent) as temp:
        stage = Path(temp)
        if source is not None:
            _prepare_source(source, stage, lock_fd)
        _run(stage, lock_fd, "Cannot create a private venv; check venv and ensurepip support.",
             sys.executable, "-I", "-m", "venv", release)
        requirement = wheel or ("." if source else f"zero-agent=={release.name}")
        _run(stage, lock_fd, "pip installation failed; check the release, supported wheels and network.",
             release / "bin/python", "-I", "-m", "pip", "--isolated", "--no-input",
             "--disable-pip-version-check", "--no-cache-dir", "install", "--only-binary=:all:",
             requirement, "aiohttp>=3.9", "psutil>=5.9")
    _verify(release, lock_fd, require_psutil=True)
    (release / ".installing").replace(release / ".managed")


def _publish(path: Path, content: str, *, initial: bool, mode: int = 0o600,
             replace_if: bytes | None = None) -> None:
    if replace_if is not None and not _matches(path, replace_if):
        return
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        candidate = Path(temp) / path.name
        candidate.write_text(content, encoding="utf-8")
        candidate.chmod(mode)
        if initial:
            os.link(candidate, path)  # refuse even a late launcher collision
        elif replace_if is None or _matches(path, replace_if):
            os.replace(candidate, path)


def _matches(path: Path, expected: bytes) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(len(expected) + 1) == expected


def _marked(directory: Path, name: str, version: str) -> bool:
    return not directory.is_symlink() and _matches(directory / name, os.fsencode(version))


def _can_bootstrap(root: Path, version: str) -> bool:
    # An empty marker retains ownership of the root and lock inode after a
    # handled failure. An interrupted build stays pinned to its own version.
    return _marked(root, ".bootstrap", version) or (
        _marked(root, ".bootstrap", "") and not os.path.lexists(root / "current")
    )


def _known(release: Path) -> bool:
    return _marked(release, ".managed", release.name)


def _create_marked(directory: Path, marker: str, version: str) -> None:
    # Publish the marker and directory together, before starting the venv.
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        staged = Path(temp)
        (staged / marker).write_text(version, encoding="ascii")
        if os.path.lexists(directory):
            raise FileExistsError(directory)
        staged.rename(directory)


def _discard_partial(release: Path) -> None:
    # Free the version path atomically, so a second interruption during
    # deletion cannot leave a partial directory that has lost its marker.
    with tempfile.TemporaryDirectory(dir=release.parent) as temp:
        release.rename(Path(temp) / release.name)


def _active(root: Path) -> str:
    error = "Use the active ~/.local/bin/zero-agent installed by python scripts/install.py."
    pointer = root / "current"
    if root.is_symlink() or not pointer.is_file() or pointer.is_symlink():
        raise _Error(error)
    current = _version(pointer.read_text(encoding="ascii").strip())
    if not _known(root / current) or (root / current).resolve() != Path(sys.prefix).resolve():
        raise _Error(error)
    return current


def reconcile_active_launcher() -> None:
    """Select this managed release's commands on entry, without writing files."""
    if os.name != "posix":
        return
    selected_bin = str(Path(sys.prefix) / "bin")
    path = os.environ.get("PATH") or os.defpath
    if path.partition(os.pathsep)[0] == selected_bin:
        return
    try:
        _active(Path.home() / ".local/share/zero-agent")
    except (_Error, OSError, RuntimeError, ValueError):
        return
    os.environ["PATH"] = selected_bin + os.pathsep + path


@contextmanager
def _update_lock(root: Path):
    import fcntl

    # The inode remains in place for interrupted builds and concurrent starts.
    with (root / ".update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Error("Another installation or update is in progress.") from None
        yield lock.fileno()


def _repair_launcher(root: Path, launcher: Path, current: str, *, dry_run: bool) -> None:
    if not (_matches(launcher, _LEGACY_LAUNCHER) or _matches(launcher, _LAUNCHER.encode("utf-8"))):
        raise _Error("Launcher is missing or customized. No replacement was made.")
    if dry_run:
        print(f"Refresh managed launcher at {launcher}")
        return
    with _update_lock(root):
        if _active(root) != current:
            raise _Error("Active release changed; retry from the current launcher.")
        _publish(launcher, _LAUNCHER, initial=False, mode=0o700, replace_if=_LEGACY_LAUNCHER)
        if not _matches(launcher, _LAUNCHER.encode("utf-8")):
            raise _Error("Launcher changed while checking for repair.")
    print(f"Managed launcher ready at {launcher}")


def _activate(release: Path, current: str | None, source: Path | None,
              wheel: Path | None, rollback: bool, launcher: Path) -> None:
    root = release.parent
    # Recheck the active or interrupted bootstrap state under the shared lock.
    with _update_lock(root) as lock_fd:
        if current is not None and _active(root) != current:
            raise _Error("Active release changed; retry from the current launcher.")
        if current is None and (os.path.lexists(launcher) or not _can_bootstrap(root, release.name)):
            raise _Error("Installation or launcher already exists; nothing replaced. Use zero-agent update.")
        if rollback or (current is None and _known(release)):
            # Releases built by earlier installers may only have aiohttp.
            # Keep their offline rollback path available.
            _verify(release, lock_fd, require_psutil=not rollback)
        else:
            if os.path.lexists(release):
                if not _marked(release, ".installing", release.name):
                    raise _Error("Release path already exists; nothing replaced. Use --rollback for saved releases.")
                _discard_partial(release)
            if current is None and _marked(root, ".bootstrap", ""):
                _publish(root / ".bootstrap", release.name, initial=False)
            _create_marked(release, ".installing", release.name)
            try:
                _build(release, source, wheel, lock_fd)
            except Exception:
                _discard_partial(release)
                if current is None:
                    _publish(root / ".bootstrap", "", initial=False)
                raise
        if current is not None:
            _publish(launcher, _LAUNCHER, initial=False, mode=0o700, replace_if=_LEGACY_LAUNCHER)
        _publish(root / "current", release.name + "\n", initial=False)
        if current is None:
            launcher.parent.mkdir(parents=True, exist_ok=True)
            _publish(launcher, _LAUNCHER, initial=True, mode=0o700)
            (root / ".bootstrap").unlink()


def _manage(args: argparse.Namespace, checkout: Path | None) -> None:
    if not (3, 11) <= sys.version_info[:2] < (3, 14) or os.name != "posix":
        raise _Error("Managed installation requires POSIX and Python 3.11–3.13.")
    root = Path.home() / ".local/share/zero-agent"
    launcher = Path.home() / ".local/bin/zero-agent"
    wheel = args.wheel.expanduser().absolute() if args.wheel else None
    source = checkout if not wheel else None
    current = None
    rollback = False
    if checkout is not None:
        if os.path.lexists(launcher):
            raise _Error("Installation or launcher already exists; nothing replaced. Use zero-agent update.")
        version = _wheel_version(wheel) if wheel else _source_version(checkout)
        if os.path.lexists(root) and not _can_bootstrap(root, version):
            raise _Error("Installation directory already exists; retry interrupted bootstrap with the original version.")
    else:
        current = _active(root)
        rollback = bool(args.rollback)
        if wheel and not args.version:
            raise _Error("Use --wheel with --version X.Y.Z.")
        if args.repair_launcher:
            _repair_launcher(root, launcher, current, dry_run=args.dry_run)
            return
        if args.version is None and args.rollback is None:
            print(f"Active: {current}. Managed releases:", *sorted(
                path.name for path in root.iterdir() if _known(path)
            ))
            return
        version = _version(args.rollback if rollback else args.version)
        if wheel and _wheel_version(wheel) != version:
            raise _Error("Wheel version does not match --version.")
        if not rollback and tuple(map(int, version.split("."))) <= tuple(map(int, current.split("."))):
            raise _Error("Choose a newer version or use --rollback X.Y.Z for a saved release.")
    release = root / version
    if rollback:
        if not _known(release) or version == current:
            raise _Error("Choose another managed release listed by zero-agent update.")
    elif (os.path.lexists(release)
          and not _marked(release, ".installing", version)
          and not (checkout is not None and _known(release))):
        raise _Error("Release path already exists; nothing replaced. Use --rollback for saved releases.")
    action = "Activate saved release" if rollback else "Install and activate"
    print(f"{action} zero-agent {version} at {release}")
    if args.dry_run:
        return

    if current is None and not os.path.lexists(root):
        root.parent.mkdir(parents=True, exist_ok=True)
        _create_marked(root, ".bootstrap", version)
    _activate(release, current, source, wheel, rollback, launcher)
    if current is None:
        print(f"Active: {version}. Run {launcher} onboard")
    else:
        print(f"Active: {version}. Restart running services. Undo: zero-agent update --rollback {current}")


def _command(argv: list[str], source: Path | None) -> int:
    parser = argparse.ArgumentParser(
        prog="python scripts/install.py" if source else "zero-agent update", allow_abbrev=False,
        description=("Install this checkout in a private user environment." if source else
                     "List managed versions, install an exact release, or reactivate a saved release."),
    )
    if not source:
        group = parser.add_mutually_exclusive_group()
        group.add_argument("--version", metavar="X.Y.Z", help="install from PyPI or --wheel")
        group.add_argument("--rollback", metavar="X.Y.Z", help="activate a saved release offline")
        group.add_argument("--repair-launcher", action="store_true",
                           help="refresh the original managed launcher without changing releases")
    parser.add_argument("--wheel", type=Path, help="trusted local wheel with compiled prompt catalogs")
    parser.add_argument("--dry-run", action="store_true", help="preview without writing or downloading")
    try:
        _manage(parser.parse_args(argv), source)
    except _Error as exc:
        print(f"Error: {exc}", file=sys.stderr)
    except (OSError, KeyError, ValueError, RuntimeError, zipfile.BadZipFile):
        print("Error: check the package, managed paths and write permissions.", file=sys.stderr)
    except KeyboardInterrupt:
        print("Interrupted. Check the active release with zero-agent update.", file=sys.stderr)
    else:
        return 0
    return 1


def install(argv: list[str], *, source: Path = Path(__file__).resolve().parents[2]) -> int:
    """Bootstrap a new installation from a checkout or local wheel."""
    return _command(argv, source)


def main(argv: list[str]) -> int:
    """Handle zero-agent update; without a target, report local versions only."""
    return _command(argv, None)
