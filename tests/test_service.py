"""Exercise the management CLI without launching a process or listening on a port."""
from __future__ import annotations

import json
import os
import site
import subprocess
import threading
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web

from zero_agent.frontends import desktop_bridge
from zero_agent.utils import service, upgrade


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    config = tmp_path / 'config.yaml'
    config.write_text(json.dumps({'extensions': {'home': str(home)}, 'sessions_dir': 'sessions'}))
    monkeypatch.setenv('ZA_CONFIG_PATH', str(config))
    monkeypatch.setenv('BRIDGE_HOST', '0.0.0.0')
    monkeypatch.delenv('ZA_DESKTOP_BRIDGE_TOKEN', raising=False)
    monkeypatch.delenv('ZA_DESKTOP_PARENT_PID', raising=False)
    monkeypatch.setattr(os, 'kill', lambda *a: pytest.fail('never signal a PID from disk'))
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('unexpected process'))
    return home / 'service'


@pytest.fixture
def listener(monkeypatch):
    bound = []

    def reserve(address, **kwargs):
        bound.append(address)
        return nullcontext()

    class Site:
        def __init__(self, runner, sock):
            pass

        async def start(self):
            pass

    monkeypatch.setattr(desktop_bridge.socket, 'create_server', reserve)
    monkeypatch.setattr(web, 'SockSite', Site)
    return bound


def test_foreground_ready_before_browser_and_cooperative_stop(runtime, listener, monkeypatch, capsys):
    opened = threading.Event()
    urls = []

    def browser(url):
        urls.append(url)
        opened.set()
        return True

    monkeypatch.setattr(webbrowser, 'open', browser)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(service.main, ['start', '--foreground', '--port', '20912', '--open'])
        try:
            assert opened.wait(5)
            assert listener == [('127.0.0.1', 20912)]
            url = urlsplit(urls[0])
            assert url.netloc == '127.0.0.1:20912' and not url.query
            token, = parse_qs(url.fragment)['token']
            assert token and 'ZA_DESKTOP_BRIDGE_TOKEN' not in os.environ
            assert service.main(['status']) == 0
            status = capsys.readouterr()
            assert 'running' in status.out and str(os.getpid()) in status.out
            assert token not in status.out + status.err
            assert all(token.encode() not in path.read_bytes() for path in runtime.iterdir())
            if os.name == 'posix':
                assert runtime.stat().st_mode & 0o077 == 0
                assert all(path.stat().st_mode & 0o077 == 0 for path in runtime.iterdir())
        finally:
            assert service.main(['stop']) == 0
        assert worker.result(timeout=5) == 0
    service.main(['status'])
    assert 'stopped' in capsys.readouterr().out


def test_detached_restart_reopens_existing_service_and_tails_logs(runtime, listener, monkeypatch, capsys):
    urls, workers = [], []

    class Child:
        def __init__(self, argv, **options):
            assert argv[0] == service.sys.executable and argv[1] == '-I'
            assert options['stdin'] == options['stderr'] == options['stdout'] == subprocess.DEVNULL
            if os.name == 'posix':
                assert options['start_new_session']
            self.pid = os.getpid()
            self.job = pool.submit(service.main, argv[7:])
            workers.append(self.job)

        def poll(self):
            return self.job.result() if self.job.done() else None

    monkeypatch.setattr(webbrowser, 'open', lambda url: urls.append(url) or True)
    monkeypatch.setattr(subprocess, 'Popen', Child)
    with ThreadPoolExecutor() as pool:
        try:
            assert service.main(['start', '--port', '20913']) == 0
            assert not urls
            assert service.main(['start', '--open']) == 0
            assert len(workers) == 1 and len(urls) == 1
            assert service.main(['restart', '--detach', '--open']) == 0
            assert workers[0].result(timeout=5) == 0
            assert len(urls) == 2 and urls[0] != urls[1]
            assert listener == [('127.0.0.1', 20913)] * 2
        finally:
            assert service.main(['stop']) == 0
    capsys.readouterr()
    assert service.main(['logs', '--lines', '1']) == 0
    tail = capsys.readouterr().out
    assert 'stopped' in tail and 'running' not in tail
    assert '#token=' not in tail


def test_stale_pid_and_symlink_are_never_authority(runtime, tmp_path, capsys):
    runtime.mkdir(mode=0o700, parents=True)
    (runtime / 'owner.json').write_text(json.dumps({
        'pid': os.getpid(), 'port': 14168, 'instance': 'f' * 32,
    }))
    assert service.main(['stop']) == 0
    assert 'stopped' in capsys.readouterr().out
    outside = tmp_path / 'outside'
    outside.write_text('private-data')
    (runtime / 'service.log').symlink_to(outside)
    assert service.main(['logs']) != 0
    result = capsys.readouterr()
    assert 'private-data' not in result.out + result.err


def test_bind_failure_never_starts_web2_or_delivers_token(runtime, monkeypatch, capsys):
    started = []

    def app_with_startup(**kwargs):
        app = web.Application()

        async def startup(app):
            started.append(True)

        app.on_startup.append(startup)
        return app

    def refuse(*args, **kwargs):
        raise OSError('occupied private-data')

    monkeypatch.setattr(desktop_bridge, 'create_app', app_with_startup)
    monkeypatch.setattr(desktop_bridge.socket, 'create_server', refuse)
    monkeypatch.setattr(webbrowser, 'open', lambda *a: pytest.fail('not our port'))
    assert service.main(['start', '--foreground', '--open']) != 0
    assert not started
    service.main(['status'])
    service.main(['logs'])
    result = capsys.readouterr()
    assert 'stopped' in result.out and 'port' in result.err
    assert 'private-data' not in result.out + result.err


def test_management_needs_no_backend_credentials(runtime, monkeypatch, capsys):
    config = runtime.parents[1] / 'config.yaml'
    data = json.loads(config.read_text())
    data['llm_backends'] = {'default': {
        'provider': 'test', 'api_key': '${ZA_TEST_UNSET_KEY}', 'api_base': '',
    }}
    config.write_text(json.dumps(data))
    monkeypatch.delenv('ZA_TEST_UNSET_KEY', raising=False)
    assert service.main(['status']) == 0
    assert service.main(['stop']) == 0
    assert runtime.is_dir()
    assert 'stopped' in capsys.readouterr().out


def test_detached_start_failure_reports_a_diagnostic_without_secrets(runtime, monkeypatch, capsys):
    class FailedChild:
        def __init__(self, argv, **kwargs):
            assert 'private-value' not in str(argv)

        def poll(self):
            return 1

    monkeypatch.setenv('ZA_DESKTOP_BRIDGE_TOKEN', 'private-value')
    monkeypatch.setattr(subprocess, 'Popen', FailedChild)
    assert service.main(['start']) != 0
    result = capsys.readouterr()
    assert '--foreground' in result.err
    assert 'private-value' not in result.out + result.err


def test_detached_service_preserves_installed_user_dependencies_and_package(tmp_path, monkeypatch):
    selected = tmp_path / 'selected' / 'zero_agent' / 'utils'
    selected.mkdir(parents=True)
    (selected.parent / '__init__.py').touch()
    (selected / 'service.py').write_text(
        'import importlib.util\n'
        'from pathlib import Path\n'
        'import fixture_dependency\n'
        'print(fixture_dependency.VALUE, Path.cwd().name)\n'
        'print(importlib.util.find_spec("fixture_workspace_only"))\n'
    )
    user_site = tmp_path / 'user-site'
    user_site.mkdir()
    (user_site / 'fixture_dependency.py').write_text('VALUE = "from user site"\n')
    cwd = tmp_path / 'workspace'
    alternate = cwd / 'zero_agent' / 'utils'
    alternate.mkdir(parents=True)
    (alternate.parent / '__init__.py').touch()
    (alternate / 'service.py').write_text('print("from workspace")\n')
    (cwd / 'fixture_workspace_only.py').touch()
    monkeypatch.chdir(cwd)
    monkeypatch.setattr(upgrade, '__file__', str(selected / 'upgrade.py'))
    monkeypatch.setattr(site, 'ENABLE_USER_SITE', True)
    monkeypatch.setattr(site, 'getusersitepackages', lambda: str(user_site))
    monkeypatch.syspath_prepend(str(user_site))

    def child(argv, **kwargs):
        result = subprocess.run(argv, capture_output=True, text=True, check=True, timeout=5)
        assert result.stdout == 'from user site workspace\nNone\n'
        return SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(service, 'subprocess', SimpleNamespace(Popen=child, DEVNULL=subprocess.DEVNULL,
                                                             CREATE_NEW_PROCESS_GROUP=0, DETACHED_PROCESS=0))
    with pytest.raises(service.ServiceError, match='Startup not confirmed'):
        service._detach(tmp_path / 'service', 20913)
