"""Scheduler service discovery matches the current channel entry points."""

from __future__ import annotations

import sys

from zero_agent.frontends.commands import scheduler_cmd


def _telegram_service() -> dict:
    return next(
        service
        for service in scheduler_cmd.list_services()
        if service["name"] == "bots/telegram_app.py"
    )


def test_bot_services_declare_explicit_match_tokens() -> None:
    service = _telegram_service()

    assert service["kind"] == "bot"
    assert service["match"]
    assert any("providers" in token or token.startswith("bots/") for token in service["match"])


def test_scheduler_matches_provider_script_and_module_cmdlines() -> None:
    service = _telegram_service()
    script = str((scheduler_cmd._BOTS_DIR / "telegram_app.py").resolve())

    assert scheduler_cmd._match_service([sys.executable, script], service) is True
    assert scheduler_cmd._match_service(
        [
            sys.executable,
            "-m",
            "zero_agent.extensions.builtin.channels.providers.telegram_app",
        ],
        service,
    ) is True


def test_scheduler_does_not_match_unrelated_processes() -> None:
    service = _telegram_service()

    assert scheduler_cmd._match_service([sys.executable, "/tmp/unrelated.py"], service) is False
    assert scheduler_cmd._match_service([], service) is False
