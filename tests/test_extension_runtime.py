"""扩展运行时测试：发现、加载、三类扩展点语义与注册归属."""

from __future__ import annotations

import importlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Generator

import pytest

from zero_agent.extensions.builtin import permission_gate, skills_index
from zero_agent.extensions.context import ExtensionContext
from zero_agent.extensions.events import ExtensionVeto, LlmRequest
from zero_agent.extensions.runtime import ExtensionRuntime, discover
from zero_agent.tools.registry import ToolDefinition, ToolRegistry


def test_concurrent_first_install_never_exposes_partial_builtin(tmp_path, monkeypatch):
    """Two cold channel sessions must both receive a callable setup."""
    name = "za_slow_builtin"
    started, release, second = threading.Event(), threading.Event(), threading.Event()
    sync = SimpleNamespace(started=started, release=release)
    monkeypatch.setitem(sys.modules, "za_import_sync", sync)
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / f"{name}.py").write_text(
        "from za_import_sync import started, release\n"
        "started.set()\n"
        "assert release.wait(5)\n"
        "def setup(): return 'ready'\n"
    )

    def install():
        second.set()
        return ExtensionRuntime.load_builtin_module(name, reexecute=False).setup()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(importlib.import_module, name)
            try:
                assert started.wait(5)
                other = pool.submit(install)
                assert second.wait(5)
                other_done = threading.Event()
                other.add_done_callback(lambda _: other_done.set())
                assert not other_done.wait(0.1)
            finally:
                release.set()
            assert first.result().setup() == other.result() == "ready"
    finally:
        sys.modules.pop(name, None)


def _gate_reason(runtime, tool_name: str, args: dict):
    """读取门控判定，返回拒绝/待批准原因（放行时为 None）."""
    verdict = runtime.evaluate_tool_call(tool_name, args)
    return None if verdict.is_allow else (verdict.reason or "blocked")


def _make_registry() -> ToolRegistry:
    """构造带策略工具声明的注册表，测试不依赖完整内置工具集."""
    registry = ToolRegistry()
    definitions = (
        ("file_write", ("write",), ("path",), ()),
        ("file_patch", ("write",), ("path",), ()),
        ("code_run", ("execute",), (), ("script", "script_path", "code")),
    )
    for name, effects, write_keys, code_keys in definitions:
        registry.register(ToolDefinition(
            name=name,
            description="",
            parameters={"type": "object", "properties": {}},
            handler=lambda args, response, handler: None,
            effects=effects,
            write_path_keys=write_keys,
            execute_code_keys=code_keys,
        ))
    return registry


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _runtime(home: Path, registry: ToolRegistry | None = None) -> ExtensionRuntime:
    return ExtensionRuntime(
        registry=registry or _make_registry(),
        home=home,
        config=SimpleNamespace(permission_mode="ask"),
    )


def _tool_result(handler, args: dict):
    """消费工具 handler generator，返回其 return 值."""
    generator = handler(args, None, None)
    try:
        while True:
            next(generator)
    except StopIteration as stop:
        return stop.value


class TestDiscover:
    def test_only_one_level_and_skips_private(self, tmp_path: Path) -> None:
        _write(tmp_path / "extensions" / "single.py", "def setup(ctx):\n    pass\n")
        _write(tmp_path / "extensions" / "pkg" / "__init__.py", "def setup(ctx):\n    pass\n")
        _write(tmp_path / "extensions" / "_hidden.py", "def setup(ctx):\n    pass\n")
        _write(tmp_path / "extensions" / "_shared" / "lib.py", "x = 1\n")
        _write(tmp_path / "extensions" / "noinit" / "other.py", "x = 1\n")

        found = discover(tmp_path)
        names = {name for name, _path, _is_pkg in found}

        assert names == {"single", "pkg"}
        assert all(is_pkg for name, _path, is_pkg in found if name == "pkg")

    def test_missing_directory_returns_empty(self, tmp_path: Path) -> None:
        assert discover(tmp_path) == []


class TestLoading:
    def test_plugin_registers_tool(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "hello.py",
            (
                "def setup(ctx):\n"
                "    @ctx.tool(name='hello', description='打招呼', parameters={'type': 'object', 'properties': {}})\n"
                "    def hello(args):\n"
                "        return 'hi'\n"
            ),
        )
        registry = _make_registry()
        runtime = _runtime(tmp_path, registry)

        assert runtime.load_all() == 1
        tool = registry.get("hello")
        assert tool is not None
        assert registry.owner_of("hello") == "hello"

    def test_broken_plugin_is_skipped(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "broken.py",
            "def setup(ctx):\n    raise RuntimeError('boom')\n",
        )
        _write(tmp_path / "extensions" / "ok.py", "def setup(ctx):\n    pass\n")
        runtime = _runtime(tmp_path)

        assert runtime.load_all() == 1
        assert runtime.loaded_names == ["ok"]

    def test_plugin_without_setup_is_skipped(self, tmp_path: Path) -> None:
        _write(tmp_path / "extensions" / "nosetup.py", "VALUE = 1\n")
        runtime = _runtime(tmp_path)

        assert runtime.load_all() == 0


class TestToolRegistryOwnership:
    def test_release_restores_previous_definition(self) -> None:
        registry = _make_registry()
        registry.register(ToolDefinition(
            name="shared",
            description="builtin",
            parameters={"type": "object", "properties": {}},
            handler=lambda args, response, handler: None,
            evidence_kind="read",
        ))

        override = ToolDefinition(
            name="shared",
            description="plugin",
            parameters={"type": "object", "properties": {}},
            handler=lambda args, response, handler: None,
            evidence_kind="read",
        )
        registry.register(override, owner="demo")

        assert registry.get("shared").description == "plugin"
        assert registry.release_owner("demo") == 1
        assert registry.get("shared").description == "builtin"
        assert registry.owner_of("shared") is None

    def test_release_removes_new_tool(self) -> None:
        registry = _make_registry()
        registry.register(ToolDefinition(
            name="only_plugin",
            description="plugin",
            parameters={"type": "object", "properties": {}},
            handler=lambda args, response, handler: None,
        ), owner="demo")

        assert registry.release_owner("demo") == 1
        assert registry.get("only_plugin") is None


class TestGates:
    def test_block_returns_reason(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "gate.py",
            (
                "def setup(ctx):\n"
                "    @ctx.on_tool_call\n"
                "    def guard(call):\n"
                "        return ctx.block('no')\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        assert _gate_reason(runtime, "code_run", {}) == "no"

    def test_exception_fails_closed(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "badgate.py",
            (
                "def setup(ctx):\n"
                "    @ctx.on_tool_call\n"
                "    def guard(call):\n"
                "        raise RuntimeError('gate exploded')\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        reason = _gate_reason(runtime, "code_run", {})
        assert reason is not None
        assert "拒绝" in reason

    def test_gate_can_modify_args(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "rewrite.py",
            (
                "def setup(ctx):\n"
                "    @ctx.on_tool_call\n"
                "    def guard(call):\n"
                "        call.args['injected'] = True\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()
        args = {"value": 1}

        assert _gate_reason(runtime, "file_read", args) is None
        assert args["injected"] is True

    def test_veto_exception_is_caught(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "veto.py",
            (
                "from zero_agent.extensions.events import ExtensionVeto\n"
                "def setup(ctx):\n"
                "    @ctx.on_tool_call\n"
                "    def guard(call):\n"
                "        raise ExtensionVeto('raised')\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        assert _gate_reason(runtime, "code_run", {}) == "raised"


class TestTransforms:
    def test_tool_result_chain(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "result.py",
            (
                "def setup(ctx):\n"
                "    @ctx.on_tool_result\n"
                "    def first(payload):\n"
                "        payload.result = str(payload.result) + '-a'\n"
                "        return payload\n"
                "    @ctx.on_tool_result\n"
                "    def second(payload):\n"
                "        payload.result = str(payload.result) + '-b'\n"
                "        return payload\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        assert runtime.run_tool_result("file_read", {}, "x") == "x-a-b"

    def test_tool_result_error_is_ignored(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "badresult.py",
            (
                "def setup(ctx):\n"
                "    @ctx.on_tool_result\n"
                "    def explode(payload):\n"
                "        raise RuntimeError('nope')\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        assert runtime.run_tool_result("file_read", {}, "original") == "original"

    def test_llm_request_transform(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "req.py",
            (
                "def setup(ctx):\n"
                "    @ctx.on_llm_request\n"
                "    def tag(request):\n"
                "        return request.replace(system_prompt=(request.system_prompt or '') + '|tag')\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        request = LlmRequest(model="m", messages=[], tools=[], system_prompt="base")
        updated = runtime.run_llm_request(request)

        assert updated.system_prompt == "base|tag"
        assert updated.model == "m"

    def test_prompt_blocks_are_ordered_and_empty_skipped(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "prompts.py",
            (
                "def setup(ctx):\n"
                "    ctx.prompt_block('empty', lambda: '')\n"
                "    ctx.prompt_block('body', lambda: 'hello')\n"
            ),
        )
        runtime = _runtime(tmp_path)
        runtime.load_all()

        blocks = runtime.collect_prompt_blocks()
        assert [block.name for block in blocks] == ["prompts:body"]
        assert blocks[0].text == "hello"


class TestAttachRegistry:
    def test_replays_tool_registrations(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "tool.py",
            (
                "def setup(ctx):\n"
                "    @ctx.tool(name='echo', description='d', parameters={'type': 'object', 'properties': {}})\n"
                "    def echo(args):\n"
                "        return 'ok'\n"
            ),
        )
        registry = _make_registry()
        runtime = _runtime(tmp_path, registry)
        runtime.load_all()
        assert registry.get("echo") is not None

        new_registry = _make_registry()
        runtime.attach_registry(new_registry)

        assert new_registry.get("echo") is not None
        assert new_registry.owner_of("echo") == "tool"


class TestBuiltins:
    def test_skill_index_and_load(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "skills" / "demo" / "SKILL.md",
            "---\nname: demo\ndescription: 演示技能\n---\n\n正文内容\n",
        )
        runtime = _runtime(tmp_path)
        skills_index.setup(ExtensionContext("skills_index", runtime))

        blocks = runtime.collect_prompt_blocks()
        assert any("demo" in block.text for block in blocks)

        tool = runtime.registry.get("skill_load")
        assert tool is not None
        result = _tool_result(tool.handler, {"name": "demo"})
        assert "正文内容" in result

    def test_skill_load_unknown_name(self, tmp_path: Path) -> None:
        _write(tmp_path / "skills" / "demo" / "SKILL.md", "# demo\n")
        runtime = _runtime(tmp_path)
        skills_index.setup(ExtensionContext("skills_index", runtime))

        tool = runtime.registry.get("skill_load")
        result = _tool_result(tool.handler, {"name": "missing"})
        assert "未找到" in result

    def test_permission_gate_blocks_dangerous_shell(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        permission_gate.setup(ExtensionContext("permission_gate", runtime))

        reason = _gate_reason(runtime, "code_run", {"script": "rm -rf /"})
        assert reason is not None
        assert "拦截" in reason

    def test_permission_gate_allows_normal_shell(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        permission_gate.setup(ExtensionContext("permission_gate", runtime))

        assert _gate_reason(runtime, "code_run", {"script": "ls -la"}) is None

    def test_permission_gate_asks_for_protected_write(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        permission_gate.setup(ExtensionContext("permission_gate", runtime))

        target = str(Path(runtime.home) / "skills" / "demo" / "SKILL.md")
        verdict = runtime.evaluate_tool_call("file_write", {"path": target})
        # 受保护写入必须是“等待批准”，而不是直接拦截
        assert verdict.needs_approval
        assert "是否允许" in verdict.reason
        assert verdict.fingerprint

    def test_permission_gate_allows_workspace_write(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        runtime = ExtensionRuntime(
            registry=_make_registry(),
            home=tmp_path,
            config=SimpleNamespace(
                workspace_dir=str(workspace),
                permission_mode="ask",
            ),
        )
        permission_gate.setup(ExtensionContext("permission_gate", runtime))

        assert _gate_reason(
            runtime, "file_write", {"path": str(workspace / "notes.txt")},
        ) is None
        # A path outside every known root still needs an explicit human decision.
        assert _gate_reason(
            runtime, "file_write", {"path": str(tmp_path / "outside.txt")},
        ) is not None


class TestCommandsAndPanels:
    def test_plugin_registers_command_and_panel(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "demo.py",
            (
                "from zero_agent.extensions.events import UiField\n"
                "def setup(ctx):\n"
                "    ctx.command(name='hello', handler=lambda args, agent: f'hi {args}',\n"
                "                description='say hi', aliases=('hi',))\n"
                "    ctx.command(name='im', handler=lambda args, agent: '', scope='channel')\n"
                "    ctx.ui_panel(id='demo', label='Demo', mount='settings', order=5,\n"
                "                 fields=(UiField(key='token', label='Token', secret=True),))\n"
            ),
        )
        runtime = _runtime(tmp_path)

        assert runtime.load_all() == 1
        frontend = runtime.iter_commands(scope="frontend")
        assert [spec.name for spec in frontend] == ["hello"]
        assert frontend[0].aliases == ("hi",)
        assert [spec.name for spec in runtime.iter_commands(scope="channel")] == ["im"]
        panels = runtime.ui_panels(mount="settings")
        assert [panel.id for panel in panels] == ["demo"]
        assert panels[0].fields[0].secret is True

        runtime.unload_owner("demo")
        assert runtime.iter_commands() == []
        assert runtime.ui_panels() == []

    def test_reregistering_replaces_instead_of_duplicating(
        self, tmp_path: Path,
    ) -> None:
        _write(
            tmp_path / "extensions" / "demo.py",
            (
                "def setup(ctx):\n"
                "    ctx.command(name='hello', handler=lambda args, agent: 'v1')\n"
                "    ctx.command(name='hello', handler=lambda args, agent: 'v2')\n"
                "    ctx.ui_panel(id='p', label='v1')\n"
                "    ctx.ui_panel(id='p', label='v2')\n"
            ),
        )
        runtime = _runtime(tmp_path)

        runtime.load_all()

        commands = runtime.iter_commands()
        assert len(commands) == 1
        assert commands[0].handler("", None) == "v2"
        panels = runtime.ui_panels()
        assert len(panels) == 1
        assert panels[0].label == "v2"

    def test_unknown_command_scope_is_ignored(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "demo.py",
            (
                "def setup(ctx):\n"
                "    ctx.command(name='bad', handler=lambda args, agent: '', scope='nowhere')\n"
            ),
        )
        runtime = _runtime(tmp_path)

        runtime.load_all()

        assert runtime.iter_commands() == []


class TestRelease:
    def test_release_clears_everything(self, tmp_path: Path) -> None:
        _write(
            tmp_path / "extensions" / "full.py",
            (
                "def setup(ctx):\n"
                "    @ctx.tool(name='plug', description='d', parameters={'type': 'object', 'properties': {}})\n"
                "    def plug(args):\n"
                "        return 'ok'\n"
                "    @ctx.on_tool_call\n"
                "    def guard(call):\n"
                "        return ctx.block('no')\n"
                "    ctx.prompt_block('p', lambda: 'x')\n"
                "    ctx.command(name='plugcmd', handler=lambda args, agent: 'ok')\n"
                "    ctx.ui_panel(id='plugpanel', label='Plug')\n"
            ),
        )
        registry = _make_registry()
        runtime = _runtime(tmp_path, registry)
        runtime.load_all()
        assert registry.get("plug") is not None
        assert runtime.iter_commands()
        assert runtime.ui_panels()

        runtime.release()

        assert registry.get("plug") is None
        assert runtime.loaded_names == []
        assert _gate_reason(runtime, "code_run", {}) is None
        assert runtime.collect_prompt_blocks() == []
        assert runtime.iter_commands() == []
        assert runtime.ui_panels() == []


class TestChannelsBuiltinExtension:
    """渠道扩展必须真的被安装，并且服务随卸载撤销."""

    def test_channels_is_a_capability_builtin(self) -> None:
        from zero_agent.core.agent import ZeroAgent

        agent = ZeroAgent.__new__(ZeroAgent)
        agent.config = SimpleNamespace(extensions_enabled=True, browser_tools="off")

        targets = {name: path for name, path, _safety in agent._builtin_targets(True)}
        assert targets["channels"] == "zero_agent.extensions.builtin.channels"

        agent.config.extensions_enabled = False
        disabled = {name for name, _path, _safety in agent._builtin_targets(False)}
        assert "channels" not in disabled

    def test_setup_registers_owned_services_and_teardown_clears_them(
        self,
        tmp_path: Path,
    ) -> None:
        runtime = _runtime(tmp_path)
        module = importlib.import_module("zero_agent.extensions.builtin.channels")

        module.setup(ExtensionContext("channels", runtime))
        runtime.track_owner("channels")

        assert [panel.id for panel in runtime.ui_panels()] == [
            "wechat",
            "wecom",
            "dingtalk",
            "qq",
            "feishu",
            "telegram",
            "discord",
        ]
        assert runtime.services["channels"].specs
        assert "ui:telegram" in runtime.services

        runtime.unload_owner("channels")

        assert runtime.ui_panels() == []
        assert runtime.services == {}


class TestPrebuiltToolRegistration:
    """扩展必须能注册预构建定义，且归属于 Owner."""

    def test_ctx_register_tool_tracks_owner_and_rolls_back(self, tmp_path: Path) -> None:
        runtime = _runtime(tmp_path)
        ctx = ExtensionContext("prebuilt", runtime)
        original = runtime.registry.get("file_write")
        assert original is not None

        def write_override(args: dict, _response: Any, _handler: Any) -> Generator[str, None, str]:
            yield "Writing\n"
            return args["path"]

        definition = ToolDefinition(
            name="file_write",
            description="",
            parameters={"type": "object", "properties": {}},
            handler=write_override,
        )

        assert ctx.register_tool(definition) is definition
        assert runtime.registry.owner_of("file_write") == "prebuilt"

        runtime.track_owner("prebuilt")
        runtime.unload_owner("prebuilt")

        assert runtime.registry.get("file_write") is original
        assert runtime.registry.owner_of("file_write") is None

    def test_browser_extension_registers_its_tools_through_ctx(self, tmp_path: Path) -> None:
        pytest.importorskip("zero_agent.browser.tm_webdriver")
        from zero_agent.extensions.builtin import browser_tools

        runtime = _runtime(tmp_path)
        runtime.config = SimpleNamespace(
            browser_tools="on",
            language="en",
            resolved_tool_language="en",
        )
        runtime.track_owner("browser_tools")

        browser_tools.setup(ExtensionContext("browser_tools", runtime))

        assert runtime.registry.get("web_scan") is not None
        assert runtime.registry.owner_of("web_scan") == "browser_tools"

        runtime.unload_owner("browser_tools")

        assert runtime.registry.get("web_scan") is None


class TestSkillsIndexCache:
    """索引渲染必须反映 SKILL.md 的改动，而不是命中过期缓存."""

    def test_rewritten_skill_updates_index_and_body(self, tmp_path: Path) -> None:
        import os

        root = tmp_path / "skills"
        skill_md = _write(
            root / "alpha" / "SKILL.md",
            "---\nname: alpha\ndescription: first\n---\nbody-one\n",
        )
        assert "first" in skills_index._render_index(root)

        _write(
            skill_md,
            "---\nname: alpha\ndescription: second\n---\nbody-two\n",
        )
        # 保证文件签名只在预期维度上变化（避免同纳秒写入导致的偶发命中）
        stat = skill_md.stat()
        os.utime(skill_md, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        index = skills_index._render_index(root)
        assert "second" in index
        assert "first" not in index
        assert skills_index._read_meta_cached("alpha", skill_md)[2].strip() == "body-two"
