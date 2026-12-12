"""Managed CLI installation, with no real venv, package install or network access."""

from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from zero_agent.utils import upgrade


pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX managed install")


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "user home"
    path.mkdir()
    monkeypatch.setenv("HOME", str(path))
    for name in ("ZA_CONFIG_PATH", "ZA_CHANNEL_SETTINGS_PATH", "ZA_SCHED_TASKS_DIR"):
        monkeypatch.delenv(name, raising=False)
    return path


def _wheel(tmp_path, version="1.0.0", *, include_catalog=True):
    wheel = tmp_path / f"zero_agent-{version}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(f"zero_agent-{version}.dist-info/METADATA",
                         f"Name: zero-agent\nVersion: {version}\n")
        archive.writestr("zero_agent/frontends/desktop/static/index.html", "web")
        archive.writestr("zero_agent/assets/sys_prompt.txt", "prompt")
        if include_catalog:
            for locale in ("en", "zh"):
                archive.writestr(f"zero_agent/assets/locale/{locale}/LC_MESSAGES/zero_agent.mo", "mo")
    return str(wheel)


def test_dry_install_does_not_touch_home_or_invoke_external_tools(home, tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    assert upgrade.install(["--wheel", _wheel(tmp_path), "--dry-run"]) == 0
    assert not list(home.iterdir())


def test_incomplete_wheel_does_not_change_environment(home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    wheel = _wheel(tmp_path, include_catalog=False)
    assert upgrade.install(["--wheel", wheel]) != 0
    assert "catalog" in capsys.readouterr().err
    assert not list(home.iterdir())


def test_collision_does_not_replace_users_command(home, tmp_path, monkeypatch):
    launcher = home / ".local/bin/zero-agent"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("personal executable")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    assert upgrade.install(["--wheel", _wheel(tmp_path)]) != 0
    assert launcher.read_text() == "personal executable"


class PackageTools:
    """External process boundary: simulate venv files and a console script."""

    def __init__(self):
        self.versions = []
        self.fail_check = False

    def __call__(self, argv, **kwargs):
        args = list(map(str, argv))
        if "venv" in args:
            release = Path(args[-1])
            (release / "bin").mkdir()
            (release / "bin/python").touch(mode=0o700)
            (release / "pyvenv.cfg").write_text("home = /test")
        elif "pip" in args and "install" in args:
            release = Path(args[0]).parent.parent
            self.versions.append(release.name)
            command = release / "bin/zero-agent"
            command.write_text(
                f"#!/bin/sh\necho {release.name}\n"
                'echo "$ZA_CONFIG_PATH" "$ZA_SCHED_TASKS_DIR" "$ZA_CHANNEL_SETTINGS_PATH"\n'
                'echo "$@"\n'
                'command -v zero-agent\n'
            )
            command.chmod(0o700)
        elif self.fail_check:
            raise subprocess.CalledProcessError(1, args, stderr="sensitive: marker")
        return subprocess.CompletedProcess(args, 0)


@pytest.fixture
def tools(monkeypatch):
    fake = PackageTools()
    monkeypatch.setattr(subprocess, "run", fake)
    return fake


def _launch(home):
    # Run only the published shell launcher, pointing at the fixture command.
    launcher = home / ".local/bin/zero-agent"
    with subprocess.Popen([launcher, "doctor", "--json"], stdout=subprocess.PIPE, text=True) as child:
        output, _ = child.communicate(timeout=5)
    assert child.returncode == 0
    return output.splitlines()


def test_install_publishes_isolated_command_and_preserves_data_paths(
    home, tmp_path, tools, monkeypatch
):
    config = home / ".zeroagent/config.yaml"
    config.parent.mkdir()
    config.write_text("user configuration")
    old_bin = home / "old-bin"
    old_bin.mkdir()
    (old_bin / "zero-agent").touch(mode=0o700)
    monkeypatch.setenv("PATH", str(old_bin))
    assert upgrade.install(["--wheel", _wheel(tmp_path)]) == 0
    assert _launch(home) == [
        "1.0.0", f"{config} {config.parent}/sche_tasks {config.parent}/channel_settings.json", "doctor --json",
        str(home / ".local/share/zero-agent/1.0.0/bin/zero-agent"),
    ]
    monkeypatch.setenv("ZA_CONFIG_PATH", "/custom/config")
    monkeypatch.setenv("ZA_SCHED_TASKS_DIR", "/custom/schedule")
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", "/custom/channels")
    assert _launch(home)[1] == "/custom/config /custom/schedule /custom/channels"
    assert config.read_text() == "user configuration"
    assert upgrade.install(["--wheel", _wheel(tmp_path, "2.0.0")]) != 0
    assert _launch(home)[0] == "1.0.0"


def test_checkout_prepares_gettext_in_isolation(tmp_path, home, monkeypatch, tools):
    source = tmp_path / "checkout"
    (source / "zero_agent").mkdir(parents=True)
    (source / "scripts").mkdir()
    (source / "zero_agent/__init__.py").touch()
    (source / "README.md").touch()
    (source / "LICENSE").touch()
    (source / "scripts/compile_prompt_catalogs.sh").touch()
    (source / "pyproject.toml").write_text('[project]\nname="zero-agent"\nversion="2.1.0"\n')
    (source / "config.yaml").write_text("private")
    compiled = []

    def simulate(argv, **kwargs):
        if str(argv[-1]).endswith("compile_prompt_catalogs.sh"):
            cwd = Path(kwargs["cwd"])
            assert cwd != source
            assert not (cwd / "config.yaml").exists()
            compiled.append(cwd)
        if "install" in argv:
            assert compiled and compiled[0].is_dir()
        return tools(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", simulate)
    monkeypatch.setenv("MSGFMT", sys.executable)
    assert upgrade.install([], source=source) == 0
    assert _launch(home)[0] == "2.1.0"
    assert not compiled[0].exists()


def test_checkout_requires_gettext_before_writing(home, monkeypatch, capsys):
    monkeypatch.setenv("MSGFMT", "/no/such/msgfmt")
    assert upgrade.install([]) != 0
    assert "msgfmt" in capsys.readouterr().err
    assert not list(home.iterdir())


@pytest.mark.parametrize("version", [(3, 10), (3, 14)])
def test_unsupported_python_rejected_before_writing(home, monkeypatch, version, capsys):
    monkeypatch.setattr(sys, "version_info", version)
    assert upgrade.install([]) != 0
    assert "3.11" in capsys.readouterr().err
    assert not list(home.iterdir())


def test_update_requires_active_managed_environment(home, tmp_path, tools, monkeypatch):
    assert upgrade.main(["--version", "1.1.0"]) != 0
    assert not list(home.iterdir())
    assert upgrade.install(["--wheel", _wheel(tmp_path)]) == 0
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "outside"))
    assert upgrade.main(["--version", "1.1.0"]) != 0
    assert tools.versions == ["1.0.0"]


@pytest.fixture
def managed(home, tmp_path, tools, monkeypatch):
    assert upgrade.install(["--wheel", _wheel(tmp_path)]) == 0
    root = home / ".local/share/zero-agent"
    monkeypatch.setattr(sys, "prefix", str(root / "1.0.0"))
    return root


def test_status_and_preview_require_no_network_or_staging(managed, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    assert upgrade.main([]) == 0
    assert "1.0.0" in capsys.readouterr().out
    assert upgrade.main(["--version", "1.2.0", "--dry-run"]) == 0
    assert not (managed / "1.2.0").exists()


@pytest.mark.parametrize("customized", [False, True])
def test_first_entry_after_older_update_selects_new_bin_and_only_repairs_managed_file(
    managed, home, tools, monkeypatch, customized,
):
    from zero_agent.runners.cli import main as cli_main

    launcher = home / ".local/bin/zero-agent"
    legacy = "".join(line for line in launcher.read_text().splitlines(keepends=True)
                     if not line.startswith("export PATH="))
    if customized:
        legacy += "# user customization\n"
    launcher.write_text(legacy)

    # The old updater selects the release without rewriting the shell
    # launcher. The selected CLI is the first new code.
    release = managed / "1.1.0"
    release.mkdir()
    tools(["python", "-m", "venv", release])
    tools([release / "bin/python", "-m", "pip", "install", "zero-agent==1.1.0"])
    (release / ".managed").write_text(release.name)
    (managed / "current").write_text(release.name + "\n")
    old_bin = managed / "1.0.0/bin"
    monkeypatch.setenv("PATH", str(old_bin))
    monkeypatch.setattr(sys, "prefix", str(release))
    assert _launch(home)[3] == str(old_bin / "zero-agent")

    cli_main(["update"])
    cli_main(["update", "--version", "1.2.0", "--dry-run"])
    assert os.environ["PATH"].split(os.pathsep) == [str(release / "bin"), str(old_bin)]
    assert launcher.read_text() == legacy
    if customized:
        assert upgrade.main(["--repair-launcher"]) != 0
        assert launcher.read_text() == legacy
    else:
        assert upgrade.main(["--repair-launcher", "--dry-run"]) == 0
        assert launcher.read_text() == legacy
        assert upgrade.main(["--repair-launcher"]) == 0
        monkeypatch.setenv("PATH", str(old_bin))
        assert _launch(home)[3] == str(release / "bin/zero-agent")


def test_update_verifies_before_switching_and_rollback_never_reinstalls(
    managed, home, tools, monkeypatch, tmp_path, capsys
):
    wheel = _wheel(tmp_path, "1.2.0")
    command = ["--version", "1.2.0", "--wheel", wheel]
    tools.fail_check = True
    assert upgrade.main(command) != 0
    assert "sensitive" not in str(capsys.readouterr())
    assert not (managed / "1.2.0").exists()
    assert _launch(home)[0] == "1.0.0"
    tools.fail_check = False
    assert upgrade.main(command) == 0
    assert _launch(home)[0] == "1.2.0"
    monkeypatch.setattr(sys, "prefix", str(managed / "1.2.0"))
    assert upgrade.main(["--rollback", "1.0.0"]) == 0
    assert _launch(home)[0] == "1.0.0"
    assert tools.versions == ["1.0.0", "1.2.0", "1.2.0"]


def test_retries_an_interrupted_update_without_touching_other_paths(
    managed, home, tmp_path
):
    release = managed / "1.2.0"
    release.mkdir()
    unrelated = managed / "1.3.0"
    unrelated.mkdir()
    (unrelated / "notes").write_text("preserve")
    (release / ".installing").write_text(release.name)
    (release / "partial").write_text("incomplete")
    assert upgrade.main(["--rollback", release.name]) != 0
    assert upgrade.main(["--version", unrelated.name]) != 0
    assert (unrelated / "notes").read_text() == "preserve"
    command = ["--version", release.name, "--wheel", _wheel(tmp_path, release.name)]
    assert upgrade.main([*command, "--dry-run"]) == 0
    assert (release / "partial").is_file()
    assert _launch(home)[0] == "1.0.0"
    assert upgrade.main(command) == 0
    assert _launch(home)[0] == release.name
    assert not (release / "partial").exists()


@pytest.mark.parametrize("verified", [False, True])
def test_bootstrap_resumes_interrupted_publication(home, tools, tmp_path, verified):
    command = ["--wheel", _wheel(tmp_path)]
    launcher = home / ".local/bin/zero-agent"
    root = home / ".local/share/zero-agent"
    release = root / "1.0.0"
    release.mkdir(parents=True)
    (root / ".bootstrap").write_text(release.name)
    if verified:
        tools(["python", "-m", "venv", release])
        tools([release / "bin/python", "-m", "pip", "install", command[-1]])
        (release / ".managed").write_text(release.name)
        (root / "current").write_text(release.name + "\n")
    else:
        (release / ".installing").write_text(release.name)
    assert not launcher.exists()
    assert upgrade.install(command) == 0
    assert _launch(home)[0] == release.name
    assert tools.versions == [release.name]


def test_failed_bootstrap_can_retry_a_corrected_version(home, tools, tmp_path, capsys):
    root = home / ".local/share/zero-agent"
    tools.fail_check = True
    assert upgrade.install(["--wheel", _wheel(tmp_path)]) != 0
    assert "sensitive" not in str(capsys.readouterr())
    assert not (root / "1.0.0").exists()
    assert not (root / "current").exists()
    tools.fail_check = False
    assert upgrade.install(["--wheel", _wheel(tmp_path, "1.0.1")]) == 0
    assert _launch(home)[0] == "1.0.1"


def test_interrupted_bootstrap_preserves_owned_retry_version(home, tools, tmp_path, monkeypatch):
    root = home / ".local/share/zero-agent"
    first_wheel = _wheel(tmp_path)

    def interrupt(argv, **kwargs):
        if "pip" in argv:
            raise KeyboardInterrupt
        return tools(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", interrupt)
    assert upgrade.install(["--wheel", first_wheel]) != 0
    assert upgrade.install(["--wheel", _wheel(tmp_path, "1.0.1")]) != 0
    assert not (root / "1.0.1").exists()
    monkeypatch.setattr(subprocess, "run", tools)
    assert upgrade.install(["--wheel", first_wheel]) == 0
    assert _launch(home)[0] == "1.0.0"


def test_only_pinned_fresh_releases_or_known_rollback_targets(managed, home, tools, tmp_path):
    for version in ("latest", "1.*", "2.0.0+local", "../outside", "1.0.0", "0.1.0"):
        assert upgrade.main(["--version", version]) != 0
    assert upgrade.main(["--version", "3.0.0", "--wheel", _wheel(tmp_path)]) != 0
    assert upgrade.main(["--rollback", "0.2.0"]) != 0
    (managed / "3.0.0").symlink_to(tmp_path, target_is_directory=True)
    assert upgrade.main(["--rollback", "3.0.0"]) != 0
    assert upgrade.main(["--version", "3.0.0"]) != 0
    assert tools.versions == ["1.0.0"]
    assert _launch(home)[0] == "1.0.0"


def test_index_update_never_uses_latest_or_host_pip(
    managed, tools, home, monkeypatch
):
    commands = []

    def simulate(argv, **kwargs):
        if "install" in argv:
            commands.append(list(map(str, argv)))
            assert "PIP_TARGET" not in kwargs["env"]
            assert "ZA_LLM_API_KEY" not in kwargs["env"]
        return tools(argv, **kwargs)

    monkeypatch.setenv("PIP_TARGET", str(home / "other-environment"))
    monkeypatch.setenv("ZA_LLM_API_KEY", "not-for-pip")
    monkeypatch.setattr(subprocess, "run", simulate)
    assert upgrade.main(["--version", "1.1.0"]) == 0
    assert commands[0][0] == str(managed / "1.1.0/bin/python")
    assert "zero-agent==1.1.0" in commands[0]
    assert {"aiohttp>=3.9", "psutil>=5.9"}.issubset(commands[0])
    assert _launch(home)[0] == "1.1.0"


@pytest.mark.parametrize("customized", [False, True])
def test_update_refreshes_only_the_recognized_legacy_launcher(
    managed, home, monkeypatch, customized
):
    launcher = home / ".local/bin/zero-agent"
    legacy = "".join(line for line in launcher.read_text().splitlines(keepends=True)
                     if not line.startswith("export PATH="))
    if customized:
        legacy += "# user customization\n"
    launcher.write_text(legacy)
    old_bin = home / "old-bin"
    old_bin.mkdir()
    (old_bin / "zero-agent").touch(mode=0o700)
    monkeypatch.setenv("PATH", str(old_bin))
    assert upgrade.main(["--version", "1.1.0", "--dry-run"]) == 0
    assert launcher.read_text() == legacy
    assert upgrade.main(["--version", "1.1.0"]) == 0
    if customized:
        assert launcher.read_text() == legacy
    else:
        assert _launch(home)[3] == str(managed / "1.1.0/bin/zero-agent")


def test_busy_installer_does_not_race_another_switch(managed, tools, home, monkeypatch):
    nested = []

    def simulate(argv, **kwargs):
        if "venv" in argv and Path(argv[-1]).name == "2.0.0":
            nested.append(upgrade.main(["--version", "1.1.0"]))
        return tools(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", simulate)
    assert upgrade.main(["--version", "2.0.0"]) == 0
    assert nested[0] != 0
    assert not (managed / "1.1.0").exists()
    assert _launch(home)[0] == "2.0.0"
