"""Offline skill distribution and plugin activation at the public CLI/runtime seams."""

import json
import os
import stat
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from zero_agent import __version__
from zero_agent.extensions import ExtensionContext, ExtensionRuntime
from zero_agent.extensions import skill_manager
from zero_agent.extensions.builtin import skills_index
from zero_agent.extensions.skill_manager import inventory, main, set_enabled
from zero_agent.tools.registry import ToolRegistry


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / 'agent'
    config = tmp_path / 'config.yaml'
    config.write_text(json.dumps({'extensions': {'home': str(root)}}), encoding='utf-8')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('ZA_CONFIG_PATH', str(config))
    monkeypatch.delenv('ZA_RELEASE_ROOT', raising=False)
    monkeypatch.delenv('ZA_RELEASE_HOME', raising=False)
    return root


def _source(root: Path, version='1.0.0', requires='>=0.0,<999', name='demo') -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'SKILL.md').write_text(
        f'---\nname: {name}\nversion: "{version}"\nrequires_zeroagent: "{requires}"\n'
        f'description: tutorial {version}\n---\nInstructions {version}\n', encoding='utf-8',
    )
    return root


def _load(runtime, name):
    handler = runtime.registry.get('skill_load').handler({'name': name}, None, None)
    with pytest.raises(StopIteration) as result:
        while True:
            next(handler)
    return result.value.value


def test_directory_lifecycle_updates_live_index_and_load(home, tmp_path, capsys):
    runtime = ExtensionRuntime(home=home, registry=ToolRegistry())
    skills_index.setup(ExtensionContext('skills_index', runtime))
    src = _source(tmp_path / 'checkout')
    (src / 'example.txt').write_text('example')
    assert main(['install', str(src)]) == 0
    capsys.readouterr()
    assert main(['list', '--json']) == 0
    assert json.loads(capsys.readouterr().out) == inventory(home) == [
        {'name': 'demo', 'version': '1.0.0', 'enabled': True, 'compatible': True},
    ]
    assert 'Instructions 1.0.0' in _load(runtime, 'demo')
    assert any('tutorial 1.0.0' in block.text for block in runtime.collect_prompt_blocks())
    set_enabled(home, 'demo', False)
    assert inventory(home)[0]['enabled'] is False
    assert not runtime.collect_prompt_blocks()
    assert '未找到' in _load(runtime, 'demo')
    (src / 'example.txt').unlink()
    _source(src, '2.0.0')
    assert main(['install', str(src)]) != 0
    assert inventory(home)[0]['version'] == '1.0.0'
    assert main(['update', 'demo', str(src)]) == 0
    assert not (home / 'skills/demo/example.txt').exists()
    assert '未找到' in _load(runtime, 'demo')
    assert main(['enable', 'demo']) == 0
    assert 'Instructions 2.0.0' in _load(runtime, 'demo')
    assert main(['disable', 'demo']) == 0
    assert main(['remove', 'demo']) == 0
    assert not inventory(home) and not (home / 'skills/demo').exists()
    assert (src / 'SKILL.md').exists()


@pytest.mark.parametrize('enabled', [False, True])
def test_toggle_overlapping_update_applies_to_the_published_skill(home, tmp_path, monkeypatch, enabled):
    src = _source(tmp_path / 'src')
    assert main(['install', str(src)]) == 0
    set_enabled(home, 'demo', not enabled)
    _source(src, '2.0.0')
    ready, publish, started, toggled = Event(), Event(), Event(), Event()
    replace_tree = skill_manager._replace_tree

    def wait_to_publish(new, dest):
        ready.set()
        assert publish.wait(timeout=5)
        replace_tree(new, dest)

    def toggle():
        started.set()
        set_enabled(home, 'demo', enabled)
        toggled.set()

    monkeypatch.setattr(skill_manager, '_replace_tree', wait_to_publish)
    with ThreadPoolExecutor(max_workers=2) as workers:
        update = workers.submit(main, ['update', str(src)])
        try:
            assert ready.wait(timeout=5)
            change = workers.submit(toggle)
            assert started.wait(timeout=5)
            assert not toggled.wait(timeout=0.1)
        finally:
            publish.set()
        assert update.result(timeout=5) == 0
        change.result(timeout=5)
    assert inventory(home) == [
        dict(name='demo', version='2.0.0', enabled=enabled, compatible=True),
    ]


def test_legacy_can_be_toggled_but_not_overwritten_or_removed(home, tmp_path):
    legacy = home / 'skills/demo'
    legacy.mkdir(parents=True)
    original = '---\nname: alias\n---\nLegacy text'
    (legacy / 'SKILL.md').write_text(original)
    assert inventory(home) == [dict(name='demo', version='', enabled=True, compatible=True)]
    set_enabled(home, 'demo', False)
    assert not list(skills_index.iter_skills(home / 'skills'))
    set_enabled(home, 'demo', True)
    assert main(['update', 'demo', str(_source(tmp_path / 'src'))]) != 0
    assert main(['remove', 'demo']) != 0
    assert (legacy / 'SKILL.md').read_text() == original
    runtime = ExtensionRuntime(home=home, registry=ToolRegistry())
    skills_index.setup(ExtensionContext('skills_index', runtime))
    assert 'Legacy text' in _load(runtime, 'alias')


@pytest.mark.skipif(os.name != 'posix', reason='POSIX directory permissions')
@pytest.mark.parametrize('old_lock', [False, True])
def test_legacy_toggle_only_needs_write_access_to_the_skill(home, old_lock):
    root = home / 'skills'
    _source(root / 'demo')
    if old_lock:
        (root / '.zeroagent-lock').touch(mode=0)
    root.chmod(0o555)
    try:
        if os.access(root, os.W_OK):
            pytest.skip('the process can write to a read-only directory')
        assert main(['disable', 'demo']) == 0
        assert inventory(home)[0]['enabled'] is False
        assert main(['enable', 'demo']) == 0
        assert inventory(home)[0]['enabled'] is True
    finally:
        root.chmod(0o755)


def test_legacy_toggle_uses_the_exact_discovered_directory_name(home):
    name = 'Legacy Tools'
    _source(home / 'skills' / name, name='alias')
    assert inventory(home)[0]['name'] == name
    assert main(['disable', name.lower()]) != 0
    assert main(['disable', 'alias']) != 0
    assert main(['disable', name]) == 0
    assert not list(skills_index.iter_skills(home / 'skills'))
    assert main(['enable', name]) == 0
    assert [discovered for discovered, _ in skills_index.iter_skills(home / 'skills')] == [name]


@pytest.mark.parametrize('linked', ['root', 'directory', 'manifest'])
def test_legacy_links_remain_discoverable_and_read_only(home, tmp_path, linked):
    name = 'Legacy Tools'
    root = home / 'skills'
    outside = _source(tmp_path / 'outside' / name)
    if linked == 'root':
        home.mkdir()
        root.symlink_to(outside.parent, target_is_directory=True)
    elif linked == 'directory':
        root.mkdir(parents=True)
        (root / name).symlink_to(outside, target_is_directory=True)
    else:
        (root / name).mkdir(parents=True)
        (root / name / 'SKILL.md').symlink_to(outside / 'SKILL.md')

    assert main(['disable', name]) != 0
    assert inventory(home) == [dict(name=name, version='1.0.0', enabled=True, compatible=True)]
    runtime = ExtensionRuntime(home=home, registry=ToolRegistry())
    skills_index.setup(ExtensionContext('skills_index', runtime))
    assert 'Instructions 1.0.0' in _load(runtime, name)


@pytest.mark.parametrize('requires', ['>=999.0', '<0.0.0', '>=0.1,invalid'])
def test_incompatible_metadata_blocks_publication_and_discovery(home, tmp_path, requires):
    src = _source(tmp_path / 'src')
    assert main(['install', str(src)]) == 0
    _source(src, '2.0.0', requires)
    assert main(['update', str(src)]) != 0
    assert inventory(home)[0]['version'] == '1.0.0'
    _source(home / 'skills/future', requires=requires, name='future')
    assert inventory(home)[1]['compatible'] is False
    assert [name for name, _ in skills_index.iter_skills(home / 'skills')] == ['demo']
    with pytest.raises(ValueError):
        set_enabled(home, 'future', True)


@pytest.mark.parametrize('name', ['../outside', '/outside', '.shadow', '_hidden', 'a\\b', 'C:demo'])
def test_untrusted_identity_cannot_select_an_install_or_control_path(home, tmp_path, name):
    src = _source(tmp_path / 'src', name=name)
    assert main(['install', str(src)]) != 0
    with pytest.raises(ValueError):
        set_enabled(home, name, False)
    assert inventory(home) == []


def test_bundle_roundtrip_includes_assets_without_importing_code(home, tmp_path):
    src = _source(tmp_path / 'src')
    (src / 'assets').mkdir()
    (src / 'assets/icon.bin').write_bytes(b'\x00\xff')
    sentinel = tmp_path / 'executed'
    (src / '__init__.py').write_text(f'from pathlib import Path\nPath({str(sentinel)!r}).touch()')
    package = tmp_path / 'portable.zip'
    assert main(['package', str(src), str(package)]) == 0
    assert main(['install', str(package)]) == 0
    assert (home / 'skills/demo/assets/icon.bin').read_bytes() == b'\x00\xff'
    _source(src, '1.1.0')
    upgrade = tmp_path / 'upgrade.zip'
    assert main(['package', str(src), str(upgrade)]) == 0
    assert main(['update', str(upgrade)]) == 0
    assert inventory(home)[0]['version'] == '1.1.0'
    assert list(skills_index.iter_skills(home / 'skills'))
    assert not sentinel.exists()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX execute and special mode bits')
@pytest.mark.parametrize('distribution', ['directory', 'package', 'zip'])
def test_distribution_preserves_only_ordinary_execute_bits(home, tmp_path, distribution):
    src = _source(tmp_path / 'src')
    helper = src / 'helper.sh'
    helper.write_text('#!/bin/sh\n')
    helper.chmod(0o7750)
    if distribution != 'directory':
        package = tmp_path / 'portable.zip'
        if distribution == 'package':
            assert main(['package', str(src), str(package)]) == 0
            with zipfile.ZipFile(package) as archive:
                assert (archive.getinfo('demo/helper.sh').external_attr >> 16) & 0o7111 == 0o110
        else:
            with zipfile.ZipFile(package, 'w') as archive:
                archive.write(src / 'SKILL.md', 'demo/SKILL.md')
                archive.write(helper, 'demo/helper.sh')
        src = package
    assert main(['install', str(src)]) == 0
    assert (home / 'skills/demo/helper.sh').stat().st_mode & 0o7111 == 0o110
    assert (home / 'skills/demo/SKILL.md').stat().st_mode & 0o7111 == 0


@pytest.mark.parametrize('entry', [
    'demo/../../escape', '/demo/root', 'demo/..\\escape', 'demo/C:drive', 'other/file',
    'demo/.env', 'demo/skill.md', 'demo/link', 'demo/large',
])
def test_rejects_unsafe_archives_before_writing_any_live_files(home, tmp_path, entry):
    src = _source(tmp_path / 'src')
    package = tmp_path / 'attack.zip'
    with zipfile.ZipFile(package, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.write(src / 'SKILL.md', 'demo/SKILL.md')
        if entry == 'demo/link':
            link = zipfile.ZipInfo(entry)
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, '../../escape')
        else:
            archive.writestr(entry, b'x' * (9 * 1024 * 1024) if entry == 'demo/large' else b'x')
    assert main(['install', str(package)]) != 0
    assert not (home / 'skills/demo').exists()
    assert not (home / 'escape').exists()


def test_links_and_malformed_metadata_are_never_followed_or_echoed(home, tmp_path, capsys):
    src = _source(tmp_path / 'src')
    link = src / 'linked'
    link.symlink_to(tmp_path)
    assert main(['install', str(src)]) != 0
    assert main(['package', str(src), str(tmp_path / 'out.zip')]) != 0
    link.unlink()
    (src / 'SKILL.md').write_text('---\nrequires_zeroagent: [private-example\n---\ntext')
    assert main(['install', str(src)]) != 0
    assert 'private-example' not in capsys.readouterr().err
    outside = _source(tmp_path / 'outside')
    (home / 'skills').mkdir(parents=True, exist_ok=True)
    (home / 'skills/demo').symlink_to(outside, target_is_directory=True)
    assert main(['remove', 'demo']) != 0
    assert main(['disable', 'demo']) != 0
    assert (outside / 'SKILL.md').exists()


@pytest.mark.parametrize('package', [False, True])
def test_plugin_compatibility_runs_before_import_and_tracks_manifest_changes(home, package):
    runtime = ExtensionRuntime(home=home, registry=ToolRegistry())
    root = home / 'extensions'
    entry = root / ('demo/__init__.py' if package else 'demo.py')
    manifest = root / ('demo/plugin.json' if package else 'demo.plugin.json')
    entry.parent.mkdir(parents=True)
    sentinel = home / 'loaded'
    entry.write_text(f'from pathlib import Path\nPath({str(sentinel)!r}).touch()\ndef setup(ctx): pass\n')
    manifest.write_text(json.dumps({'version': '1.0', 'requires_zeroagent': '>=999.0'}))
    assert 'requires_zeroagent' in runtime.sync_plugins()['failed']['demo']
    assert not sentinel.exists()
    manifest.write_text(json.dumps({'requires_zeroagent': f'=={__version__}'}))
    assert runtime.sync_plugins()['loaded'] == ['demo']
    assert sentinel.exists()
    sentinel.unlink()
    manifest.write_text('{private-example')
    report = runtime.sync_plugins()
    assert 'demo' in report['failed'] and 'private-example' not in str(report)
    assert not sentinel.exists()
    manifest.unlink()
    assert runtime.sync_plugins()['loaded'] == ['demo']
    runtime.unload_all_plugins()


def test_plugin_manifest_cannot_bypass_release_guard(home, tmp_path):
    from zero_agent.release.store import CandidateStore, propose_candidate

    store = CandidateStore(home=home, project_root_path=tmp_path)
    source = tmp_path / 'demo.py'
    source.write_text('def setup(ctx): pass\n')
    record = propose_candidate(store, kind='plugin', name='demo', source=source)
    root = home / 'extensions'
    root.mkdir(exist_ok=True)
    (root / 'demo.py').write_bytes(source.read_bytes())
    (root / 'demo.plugin.json').write_text('{"requires_zeroagent": ">=0.0"}')
    runtime = ExtensionRuntime(home=home, registry=ToolRegistry())
    assert record.id in runtime.sync_plugins()['failed']['demo']


def test_offline_management_needs_no_provider_credentials(home, tmp_path, monkeypatch):
    monkeypatch.delenv('OFFLINE_UNSET_KEY', raising=False)
    (tmp_path / 'config.yaml').write_text(json.dumps({
        'extensions': {'home': str(home)},
        'llm_backends': {'demo': {'api_key': '${OFFLINE_UNSET_KEY}'}},
    }))
    src = _source(tmp_path / 'checkout')
    assert main(['install', str(src)]) == 0
    set_enabled(home, 'demo', False)
    bundle = tmp_path / 'export.zip'
    assert main(['package', str(home / 'skills/demo'), str(bundle)]) == 0
    assert main(['remove', 'demo']) == 0
    assert main(['install', str(bundle)]) == 0
    assert inventory(home)[0]['enabled'] is True


def test_name_mismatch_and_unsafe_replacement_preserve_installed_tree(home, tmp_path):
    source = _source(tmp_path / 'demo')
    assert main(['install', str(source)]) == 0
    set_enabled(home, 'demo', False)
    other = _source(tmp_path / 'other', name='other')
    assert main(['update', 'demo', str(other)]) != 0
    (source / 'SKILL.md').write_text('---\nname: demo\nversion: [x,y]\n---\ninvalid')
    assert main(['update', 'demo', str(source)]) != 0
    assert inventory(home) == [dict(name='demo', version='1.0.0', enabled=False, compatible=True)]
    set_enabled(home, 'demo', True)
    runtime = ExtensionRuntime(home=home, registry=ToolRegistry())
    skills_index.setup(ExtensionContext('skills_index', runtime))
    assert 'Instructions 1.0.0' in _load(runtime, 'demo')


def test_malformed_compatibility_is_visible_but_not_active_or_echoed(home, capsys):
    src = _source(home / 'skills/demo')
    (src / 'SKILL.md').write_text('---\nrequires_zeroagent: [private-example\n---\ntext')
    _source(home / 'skills/other', version='private-example', name='other')
    assert main(['list', '--json']) == 0
    out = capsys.readouterr().out
    assert 'private-example' not in out
    assert {row['name']: row['compatible'] for row in json.loads(out)} == {
        'demo': False, 'other': False,
    }
    assert not list(skills_index.iter_skills(home / 'skills'))
