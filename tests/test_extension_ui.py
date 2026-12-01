"""Consumers for extension-contributed commands and UI panels."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from zero_agent.extensions.builtin.channels import common as channel_common
from zero_agent.extensions.events import CommandSpec, UiAction, UiField, UiPanel
from zero_agent.frontends import desktop_bridge


def _agent():
    frontend = CommandSpec(
        name="ping",
        handler=lambda args, agent: f"pong:{args}",
        description="ping the agent",
        arg_hint="<text>",
        scope="frontend",
    )
    channel = CommandSpec(
        name="im",
        handler=lambda args, agent: f"im:{args}",
        description="channel command",
        aliases=("imc",),
        scope="channel",
    )
    panel = UiPanel(
        id="wechat",
        label="微信",
        fields=(UiField(key="token", label="Token", type="password", secret=True),),
        actions=(UiAction(id="save", label="保存"),),
        mount="channels",
    )
    store = {"value": 1}
    services = {
        "ui:wechat": {
            "read": lambda: dict(store),
            "write": lambda values: store.update(values) or dict(store),
            "actions": {"save": lambda: {"saved": True}},
        }
    }
    extensions = SimpleNamespace(
        iter_commands=lambda scope=None: [
            spec for spec in (frontend, channel) if scope is None or spec.scope == scope
        ],
        ui_panels=lambda mount=None: [panel],
        services=services,
    )
    return SimpleNamespace(extensions=extensions)


def test_desktop_palette_includes_frontend_extension_commands() -> None:
    entries = desktop_bridge.extension_palette_entries(_agent())

    assert entries == [
        {
            "cmd": "/ping",
            "argHint": "<text>",
            "description": "ping the agent",
        }
    ]


def test_panel_declarations_serialize_fields_and_actions() -> None:
    panels = desktop_bridge.panel_declarations(_agent())

    assert panels[0]["id"] == "wechat"
    assert panels[0]["mount"] == "channels"
    assert panels[0]["fields"][0]["secret"] is True
    assert panels[0]["actions"][0]["id"] == "save"


def test_panel_service_reads_writes_and_dispatches_actions() -> None:
    agent = _agent()
    service = desktop_bridge.panel_service(agent, "wechat")

    assert service["read"]() == {"value": 1}
    assert service["write"]({"value": 7}) == {"value": 7}
    assert service["actions"]["save"]() == {"saved": True}


def test_panel_service_reports_unknown_panels() -> None:
    try:
        desktop_bridge.panel_service(_agent(), "telegram")
    except KeyError as exc:
        assert "telegram" in str(exc)
    else:  # pragma: no cover - defensive
        raise AssertionError("unknown panel must raise KeyError")


def test_im_dispatches_channel_scoped_extension_commands() -> None:
    runner = SimpleNamespace(_agent=_agent())

    assert channel_common.handle_extension_channel_command(runner, "/im hello") == "im:hello"
    assert channel_common.handle_extension_channel_command(runner, "/imc hi") == "im:hi"
    # frontend-scoped commands must not leak into IM channels
    assert channel_common.handle_extension_channel_command(runner, "/ping hi") is None


def test_im_ignores_agents_without_a_runtime() -> None:
    assert channel_common.handle_extension_channel_command(SimpleNamespace(), "/im hi") is None


@pytest.mark.asyncio
async def test_panel_routes_serve_declarations_and_dispatch_services(monkeypatch) -> None:
    agent = _agent()
    monkeypatch.setattr(
        desktop_bridge.manager,
        "sessions",
        {"s": SimpleNamespace(agent=agent)},
    )
    monkeypatch.setattr(desktop_bridge.manager, "active_session_id", "s")
    security = desktop_bridge.BridgeSecurity(
        host="127.0.0.1",
        port=14168,
        token="secret",
        token_explicit=True,
        allowed_origins=frozenset({"http://127.0.0.1:14168"}),
        allow_remote=False,
    )
    client = TestClient(TestServer(desktop_bridge.create_app(security=security)))
    await client.start_server()
    headers = {"Authorization": "Bearer secret"}
    try:
        response = await client.get("/extensions/panels", headers=headers)
        payload = await response.json()
        assert response.status == 200
        assert [panel["id"] for panel in payload["panels"]] == ["wechat"]

        response = await client.get("/extensions/panels/wechat", headers=headers)
        assert (await response.json())["panel"] == {"value": 1}

        response = await client.post(
            "/extensions/panels/wechat",
            json={"values": {"value": 5}},
            headers=headers,
        )
        assert (await response.json())["panel"] == {"value": 5}

        response = await client.post(
            "/extensions/panels/wechat/actions/save",
            headers=headers,
        )
        assert (await response.json())["result"] == {"saved": True}

        response = await client.get("/extensions/panels/missing", headers=headers)
        assert response.status == 404
    finally:
        await client.close()
