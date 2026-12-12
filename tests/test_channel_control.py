"""Tests for channel definitions, link state, and desktop lifecycle helpers."""

from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from zero_agent.extensions.builtin.channels import control as channel_control


def test_channel_definitions_are_stable():
    assert [item.id for item in channel_control.channel_definitions()] == [
        "wechat",
        "wecom",
        "dingtalk",
        "qq",
        "feishu",
        "telegram",
        "discord",
    ]
    expected_required = {
        "wechat": ("wechat_allowed_users",),
        "wecom": ("wecom_bot_id", "wecom_secret", "wecom_allowed_users"),
        "dingtalk": (
            "dingtalk_client_id",
            "dingtalk_client_secret",
            "dingtalk_allowed_users",
        ),
        "qq": ("qq_app_id", "qq_app_secret", "qq_allowed_users"),
        "feishu": ("fs_app_id", "fs_app_secret", "fs_allowed_users"),
        "telegram": ("tg_bot_token", "tg_allowed_users"),
        "discord": ("discord_bot_token", "discord_allowed_users"),
    }
    for channel_id, keys in expected_required.items():
        assert channel_control.channel_definition(channel_id).required_keys == keys


def test_link_state_defaults_to_true_and_round_trips(monkeypatch, tmp_path):
    path = tmp_path / "channels.json"
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(path))

    assert channel_control.is_channel_linked("telegram") is True

    channel_control.set_channel_linked("telegram", False)

    assert channel_control.is_channel_linked("telegram") is False
    assert channel_control.get_channel_settings()["telegram"] == {"linked": False}
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "telegram": {"linked": False},
    }


def test_relative_link_state_path_is_project_relative(monkeypatch):
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", "nested/channel-settings.json")

    assert channel_control.channel_settings_path() == (
        channel_control._PROJECT_ROOT / "nested" / "channel-settings.json"
    )


def test_corrupt_link_state_fails_open(monkeypatch, tmp_path):
    path = tmp_path / "channels.json"
    path.write_text("not-json", encoding="utf-8")
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(path))

    assert channel_control.is_channel_linked("telegram") is True
    assert channel_control.get_channel_settings() == {}


def test_link_write_fails_closed_on_unreadable_settings(monkeypatch, tmp_path):
    path = tmp_path / "channels.json"
    contents = '{"telegram": {"linked": false}}'
    path.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(path))
    open_path = type(path).open

    def unreadable(self, *args, **kwargs):
        if self == path:
            raise PermissionError("settings unreadable")
        return open_path(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(path), "open", unreadable)
        with pytest.raises(PermissionError):
            channel_control.set_channel_linked("discord", True)

    assert path.read_text(encoding="utf-8") == contents
    assert not channel_control.is_channel_linked_for_delivery("telegram")


def test_link_write_preserves_unrelated_entries_and_metadata(monkeypatch, tmp_path):
    path = tmp_path / "channels.json"
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(path))
    data = {
        "telegram": {"linked": False, "extra": 1},
        "discord": {"linked": False, "extra": 2},
        "future-channel": {"linked": False, "extra": 3},
    }
    path.write_text(json.dumps(data), encoding="utf-8")

    assert channel_control.set_channel_linked("discord", True) == {
        "telegram": {"linked": False}, "discord": {"linked": True},
    }
    data["discord"]["linked"] = True
    assert json.loads(path.read_text(encoding="utf-8")) == data


def test_unknown_channel_is_rejected(monkeypatch, tmp_path):
    monkeypatch.setenv("ZA_CHANNEL_SETTINGS_PATH", str(tmp_path / "channels.json"))

    with pytest.raises(KeyError):
        channel_control.set_channel_linked("unknown", False)


def test_required_configuration_is_checked_without_exposing_values():
    telegram = channel_control.channel_definition("telegram")
    assert channel_control.channel_is_configured(
        telegram,
        {"tg_bot_token": "token", "tg_allowed_users": ["1001"]},
    ) is True
    assert channel_control.channel_is_configured(
        telegram,
        {"tg_bot_token": "token", "tg_allowed_users": []},
    ) is False
    assert channel_control.channel_is_configured(telegram, {"tg_bot_token": ""}) is False
    assert channel_control.channel_is_configured(telegram, {}) is False

    # A token without an allow list is not a usable private bot.
    for channel_id, token_keys in {
        "discord": {"discord_bot_token": "token"},
        "dingtalk": {
            "dingtalk_client_id": "id",
            "dingtalk_client_secret": "secret",
        },
        "qq": {"qq_app_id": "id", "qq_app_secret": "secret"},
        "feishu": {"fs_app_id": "id", "fs_app_secret": "secret"},
        "wecom": {"wecom_bot_id": "id", "wecom_secret": "secret"},
    }.items():
        definition = channel_control.channel_definition(channel_id)
        assert channel_control.channel_is_configured(definition, token_keys) is False
        allowed_key = next(
            key for key in definition.required_keys if key.endswith("_allowed_users")
        )
        assert channel_control.channel_is_configured(
            definition, {**token_keys, allowed_key: ["1001"]}
        ) is True

class _LiveProcess:
    def __init__(self, pid=4321):
        self.pid = pid
        self.returncode = None

    def poll(self):
        return self.returncode


def test_channel_status_includes_configuration_and_link(monkeypatch):
    from zero_agent.extensions.builtin.channels import supervisor
    from zero_agent.frontends import desktop_commands

    monkeypatch.setattr(
        supervisor,
        "running_channels",
        lambda specs: {"bots/telegram_app.py": [321]},
    )
    monkeypatch.setattr(
        channel_control,
        "get_channel_settings",
        lambda: {"telegram": {"linked": False}},
    )
    monkeypatch.setattr(
        channel_control,
        "channel_is_configured",
        lambda definition, keys=None: True,
    )

    row = next(item for item in desktop_commands.channel_statuses() if item["id"] == "telegram")

    assert row["running"] is True
    assert row["pid"] == 321
    assert row["linked"] is False
    assert row["configured"] is True
    assert "tg_bot_token" in row["requiredKeys"]


def test_start_channel_rejects_missing_configuration(monkeypatch):
    from zero_agent.frontends import desktop_commands

    monkeypatch.setattr(
        channel_control,
        "channel_is_configured",
        lambda definition, keys=None: False,
    )

    ok, message = desktop_commands.start_channel("telegram")

    assert ok is False
    assert "未配置" in message


def test_start_channel_spawns_the_declared_entrypoint(monkeypatch):
    from zero_agent.extensions.builtin.channels import supervisor
    from zero_agent.frontends import desktop_commands

    process = _LiveProcess()
    calls = []
    monkeypatch.setattr(
        channel_control,
        "channel_is_configured",
        lambda definition, keys=None: True,
    )
    monkeypatch.setattr(
        channel_control,
        "missing_configuration",
        lambda definition, keys=None: (),
    )
    monkeypatch.setattr(supervisor, "running_channels", lambda specs: {})
    monkeypatch.setattr(
        supervisor.subprocess,
        "Popen",
        lambda command, **kwargs: calls.append((command, kwargs)) or process,
    )
    monkeypatch.setattr(supervisor.time, "sleep", lambda _seconds: None)

    ok, message = desktop_commands.start_channel("telegram")

    assert ok is True, message
    assert "telegram_app.py" in calls[0][0][-1]
    assert "Started" in message


def test_channel_process_scan_uses_exact_script_and_keeps_duplicates(monkeypatch):
    from zero_agent.extensions.builtin.channels import supervisor
    from zero_agent.frontends import desktop_commands

    class FakeProcess:
        def __init__(self, pid, cmdline):
            self.info = {"pid": pid, "name": "Python"}
            self._cmdline = cmdline

        def cmdline(self):
            return self._cmdline

    script = str(
        supervisor.channel_script(channel_control.channel_definition("telegram"))
    )
    processes = [
        FakeProcess(101, [sys.executable, script]),
        FakeProcess(102, [sys.executable, script]),
        FakeProcess(103, [sys.executable, f"{script}.backup"]),
        FakeProcess(104, [sys.executable, "/tmp/unrelated.py", script]),
        FakeProcess(105, [sys.executable, "-m", "zero_agent.extensions.builtin.channels.providers.telegram_app"]),
    ]
    fake_psutil = type(
        "FakePsutil",
        (),
        {"process_iter": staticmethod(lambda _attrs: processes)},
    )()
    monkeypatch.setitem(sys.modules, "psutil", fake_psutil)

    assert supervisor.running_channels(channel_control.channel_definitions()) == {
        "bots/telegram_app.py": [101, 102, 105],
    }


def test_stop_channel_terminates_all_verified_processes(monkeypatch):
    from zero_agent.extensions.builtin.channels import supervisor
    from zero_agent.frontends import desktop_commands

    class FakeProcess:
        def __init__(self, pid, cmdline):
            self.pid = pid
            self._cmdline = cmdline
            self._create_time = float(pid)
            self.terminated = False

        def cmdline(self):
            return self._cmdline

        def create_time(self):
            return self._create_time

        def children(self, recursive=False):
            return []

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.terminated = True

    script = str(
        supervisor.channel_script(channel_control.channel_definition("telegram"))
    )
    processes = {
        pid: FakeProcess(pid, [sys.executable, script])
        for pid in (201, 202)
    }

    class FakePsutil:
        class NoSuchProcess(Exception):
            pass

        @staticmethod
        def Process(pid):
            return processes[pid]

        @staticmethod
        def wait_procs(items, timeout):
            return items, []

    monkeypatch.setitem(sys.modules, "psutil", FakePsutil)
    monkeypatch.setattr(
        supervisor,
        "running_channels",
        lambda specs: {"bots/telegram_app.py": [201, 202]},
    )

    ok, message = desktop_commands.stop_channel("telegram")

    assert ok is True
    assert "pids=201,202" in message
    assert all(process.terminated for process in processes.values())


@pytest.mark.asyncio
async def test_wecom_welcome_is_ignored_when_unlinked(monkeypatch):
    sdk = types.ModuleType("wecom_aibot_sdk")
    sdk.WSClient = type("WSClient", (), {})
    sdk.generate_req_id = lambda _prefix: "request-id"
    monkeypatch.setitem(sys.modules, "wecom_aibot_sdk", sdk)

    module = importlib.import_module("zero_agent.extensions.builtin.channels.providers.wecom_app")
    monkeypatch.setattr(module, "WELCOME", "welcome")
    monkeypatch.setattr(module, "channel_is_linked", lambda _source: False)

    class FakeClient:
        def __init__(self):
            self.calls = []

        async def reply_welcome(self, *args):
            self.calls.append(args)

    app = object.__new__(module.WeComApp)
    app.client = FakeClient()
    await app.on_enter_chat(object())

    assert app.client.calls == []


@pytest.mark.asyncio
async def test_mixin_ignores_commands_when_unlinked(monkeypatch):
    from zero_agent.extensions.builtin.channels import common

    class FakeBot(common.AgentBotMixin):
        source = "telegram"

        def __init__(self):
            super().__init__(router=None, user_tasks={})
            self.sent = []

        async def send_text(self, _chat_id, content, **_ctx):
            self.sent.append(content)

    monkeypatch.setattr(common, "channel_is_linked", lambda _source: False)

    bot = FakeBot()
    await bot.handle_command("chat", "/help")
    await bot.run_agent("chat", "ignored")

    assert bot.sent == []


def test_start_reflect_task_launches_the_real_runner(monkeypatch):
    from zero_agent.frontends import desktop_commands

    calls = []

    class AliveProcess:
        pid = 4321

        def poll(self):
            return None

    monkeypatch.setattr(
        desktop_commands.subprocess,
        "Popen",
        lambda command, **kwargs: calls.append((command, kwargs)) or AliveProcess(),
    )
    monkeypatch.setattr(desktop_commands.time, "sleep", lambda _seconds: None)

    ok, message = desktop_commands.start_reflect_task("scheduler")

    assert ok is True, message
    command, kwargs = calls[0]
    assert command == [
        desktop_commands.sys.executable,
        "-m",
        "zero_agent.runners.cli",
        "--reflect",
        str(desktop_commands._ROOT / "reflect" / "scheduler.py"),
    ]
    assert kwargs["cwd"] == str(desktop_commands._ROOT.parent)
