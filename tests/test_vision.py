"""Tests for config-driven multimodal backend calls."""

import base64
from types import SimpleNamespace

import pytest

from zero_agent.core.config import AgentConfig, LLMBackendConfig
from zero_agent.core.loop import AgentLoop
from zero_agent.core.exceptions import LLMError
from zero_agent.core.types import StepAction
from zero_agent.llm import sessions as sessions_module
from zero_agent.llm.sessions import LiteLLMSession
from zero_agent.tools.registry import ToolRegistry
from zero_agent.utils.image_input import build_initial_user_content


def _response(text: str):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=text),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


def test_vision_uses_backend_connection_and_image_content(monkeypatch) -> None:
    config = LLMBackendConfig(
        name="gpt-vision",
        provider="openai",
        api_key="configured-key",
        api_base="https://relay.example/v1",
        model="gpt-text",
        vision=True,
        vision_model="gpt-vision-model",
        vision_max_tokens=1024,
        stream=True,
    )
    session = LiteLLMSession(config)
    captured = {}

    monkeypatch.setattr(
        sessions_module,
        "_image_to_data_url",
        lambda *_: "data:image/jpeg;base64,encoded",
    )

    def fake_completion(**kwargs):
        captured.update(kwargs)
        return _response("image understood")

    monkeypatch.setattr(sessions_module.litellm, "completion", fake_completion)

    assert session.vision("screen.png", "describe this") == "image understood"
    assert captured["model"] == "gpt-vision-model"
    assert captured["api_key"] == "configured-key"
    assert captured["api_base"] == "https://relay.example/v1"
    assert captured["max_tokens"] == 1024
    content = captured["messages"][0]["content"]
    assert {part["type"] for part in content} == {"text", "image_url"}
    assert content[1]["image_url"]["url"] == "data:image/jpeg;base64,encoded"


def test_vision_rejects_backend_without_vision_capability() -> None:
    session = LiteLLMSession(
        LLMBackendConfig(
            name="text-only",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="text-model",
            vision=False,
        )
    )

    with pytest.raises(LLMError, match="vision"):
        session.vision("screen.png", "describe this")


def test_openai_compatible_backend_forwards_explicit_thinking_config() -> None:
    session = LiteLLMSession(
        LLMBackendConfig(
            name="deepseek",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="deepseek-text",
            thinking_type="enabled",
            thinking_budget_tokens=4096,
        )
    )

    kwargs = session._build_completion_kwargs(
        messages=[{"role": "user", "content": "hello"}],
        tools=None,
        stream=False,
    )

    assert kwargs["thinking"] == {"type": "enabled", "budget_tokens": 4096}

def test_vision_tool_uses_first_visual_backend_when_default_is_text_only() -> None:
    calls = []
    config = AgentConfig(
        default_backend="text",
        llm_backends={
            "text": LLMBackendConfig(
                name="text",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="deepseek-text",
                vision=False,
            ),
            "visual": LLMBackendConfig(
                name="visual",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="gpt-vision",
                vision=True,
            ),
        },
    )
    tool = ToolRegistry.with_builtins(config).get("vision")
    assert tool is not None

    class VisualSession:
        def vision(self, image_path, prompt):
            calls.append((image_path, prompt))
            return "image understood"

    class Handler:
        parent = type("Parent", (), {"_sessions": {"visual": VisualSession()}})()

    result = tool.handler({"image_path": "screen.png", "prompt": "describe"}, None, Handler())
    assert next(result).startswith("[Action] Analyzing image")
    with pytest.raises(StopIteration) as stopped:
        next(result)
    outcome = stopped.value.value

    assert outcome.data == {
        "status": "success",
        "backend": "visual",
        "content": "image understood",
    }
    assert calls == [("screen.png", "describe")]
    assert outcome.action is StepAction.CONTINUE
    assert outcome.next_prompt is None


def test_vision_tool_prefers_the_live_selected_visual_backend() -> None:
    calls = []
    config = AgentConfig(
        default_backend="text",
        llm_backends={
            "text": LLMBackendConfig(
                name="text",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="text-model",
                vision=False,
            ),
            "visual": LLMBackendConfig(
                name="visual",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="visual-model",
                vision=True,
            ),
            "other-visual": LLMBackendConfig(
                name="other-visual",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="other-visual-model",
                vision=True,
            ),
        },
    )
    tool = ToolRegistry.with_builtins(config).get("vision")
    assert tool is not None

    class VisualSession:
        def vision(self, image_path, prompt):
            calls.append((image_path, prompt))
            return "selected backend understood"

    selected = VisualSession()

    class Parent:
        client = selected
        _sessions = {"text": object(), "visual": selected, "other-visual": object()}

    class Handler:
        parent = Parent()

    result = tool.handler({"image_path": "screen.png", "prompt": "describe"}, None, Handler())
    next(result)
    with pytest.raises(StopIteration) as stopped:
        next(result)

    assert stopped.value.value.data["backend"] == "visual"
    assert calls == [("screen.png", "describe")]


def test_vision_tool_rejects_explicit_text_only_backend() -> None:
    config = AgentConfig(
        default_backend="text",
        llm_backends={
            "text": LLMBackendConfig(
                name="text",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="deepseek-text",
                vision=False,
            ),
            "visual": LLMBackendConfig(
                name="visual",
                provider="openai",
                api_key="key",
                api_base="https://relay.example/v1",
                model="gpt-vision",
                vision=True,
            ),
        },
    )
    tool = ToolRegistry.with_builtins(config).get("vision")
    assert tool is not None

    class Handler:
        parent = type("Parent", (), {"_sessions": {}})()

    result = tool.handler(
        {"image_path": "screen.png", "backend": "text"},
        None,
        Handler(),
    )
    with pytest.raises(StopIteration) as stopped:
        next(result)
    outcome = stopped.value.value

    assert outcome.data["status"] == "error"
    assert "does not support vision" in outcome.data["msg"]
    assert outcome.action is StepAction.CONTINUE
    assert outcome.next_prompt is None

def test_anthropic_vision_uses_base64_image_source(monkeypatch) -> None:
    session = LiteLLMSession(
        LLMBackendConfig(
            name="anthropic-vision",
            provider="anthropic",
            api_key="key",
            api_base="https://api.anthropic.com",
            model="claude-vision",
            vision=True,
        )
    )
    monkeypatch.setattr(
        sessions_module,
        "_image_to_data_url",
        lambda *_: "data:image/jpeg;base64,encoded",
    )
    captured = {}
    monkeypatch.setattr(
        sessions_module.litellm,
        "completion",
        lambda **kwargs: (captured.update(kwargs) or _response("ok")),
    )

    assert session.vision("screen.png") == "ok"
    image = captured["messages"][0]["content"][1]
    assert image == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": "encoded"},
    }


def test_vision_invalid_image_raises_llm_error() -> None:
    session = LiteLLMSession(
        LLMBackendConfig(
            name="vision",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="vision-model",
            vision=True,
        )
    )

    with pytest.raises(LLMError, match="image preparation"):
        session.vision("missing-image.png")

def test_failover_session_delegates_vision_to_active_backend() -> None:
    from zero_agent.llm.failover import AutoFailoverSession

    class Client:
        name = "visual"
        config = LLMBackendConfig(
            name="visual",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="vision-model",
            vision=True,
        )

        def vision(self, image_input, prompt, **kwargs):
            return "delegated"

    session = AutoFailoverSession(Client(), [])
    assert session.vision("screen.png", "describe") == "delegated"


# ---- native image attachments (path refs expanded at request time) ----

_PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    "+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _native_messages(path) -> list[dict]:
    return [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": f"look [image:{path}]"},
                {"type": "image_ref", "path": str(path)},
            ],
        }
    ]


def test_image_ref_expands_only_at_wire_boundary(tmp_path) -> None:
    image = tmp_path / "screen.png"
    image.write_bytes(_PNG_1X1)
    session = LiteLLMSession(
        LLMBackendConfig(
            name="vision",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="vision-model",
            vision=True,
        )
    )
    messages = _native_messages(image)

    wire = session._provider_messages(messages)

    assert messages[0]["content"][1] == {"type": "image_ref", "path": str(image)}
    content = wire[0]["content"]
    assert [part["type"] for part in content] == ["text", "image_url"]
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_text_only_backend_drops_image_bytes_but_keeps_path(tmp_path) -> None:
    image = tmp_path / "screen.png"
    image.write_bytes(_PNG_1X1)
    session = LiteLLMSession(
        LLMBackendConfig(
            name="text",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="text-model",
            vision=False,
        )
    )

    wire = session._provider_messages(_native_messages(image))

    assert all(part["type"] != "image_url" for part in wire[0]["content"])
    assert f"[image:{image}]" in wire[0]["content"][0]["text"]


def test_anthropic_image_ref_uses_native_source_block(tmp_path) -> None:
    image = tmp_path / "screen.png"
    image.write_bytes(_PNG_1X1)
    session = LiteLLMSession(
        LLMBackendConfig(
            name="claude",
            provider="anthropic",
            api_key="key",
            api_base="https://relay.example/v1",
            model="claude-model",
            vision=True,
        )
    )

    wire = session._provider_messages(_native_messages(image))

    image_blocks = [part for part in wire[0]["content"] if part["type"] == "image"]
    assert len(image_blocks) == 1
    assert image_blocks[0]["source"]["type"] == "base64"
    assert image_blocks[0]["source"]["media_type"] == "image/png"


def test_old_image_refs_are_not_resent(tmp_path) -> None:
    session = LiteLLMSession(
        LLMBackendConfig(
            name="vision",
            provider="openai",
            api_key="key",
            api_base="https://relay.example/v1",
            model="vision-model",
            vision=True,
        )
    )
    image = tmp_path / "screen.png"
    image.write_bytes(_PNG_1X1)
    messages = [
        {"role": "user", "content": [{"type": "image_ref", "path": str(image)}]}
        for _ in range(session._MAX_CONTEXT_IMAGES + 2)
    ]

    wire = session._provider_messages(messages)

    image_parts = [
        part
        for message in wire
        for part in message["content"]
        if part["type"] == "image_url"
    ]
    # The latest attachment message is always fully expanded; only older
    # messages are capped, and each has one ref here.
    assert len(image_parts) == session._MAX_CONTEXT_IMAGES + 1
    markers = [
        part["text"]
        for message in wire
        for part in message["content"]
        if part["type"] == "text"
    ]
    assert markers.count(f"[image:{image}]") == 1


def test_image_encoding_preserves_png_alpha(tmp_path) -> None:
    from io import BytesIO
    from PIL import Image

    image = tmp_path / "alpha.png"
    Image.new("RGBA", (32, 32), (255, 0, 0, 128)).save(image)

    url = sessions_module._image_to_data_url(str(image), 1_440_000, 500_000)

    assert url.startswith("data:image/png;base64,")
    decoded = base64.b64decode(url.split(",", 1)[1])
    with Image.open(BytesIO(decoded)) as restored:
        assert restored.mode == "RGBA"


def test_build_initial_user_content_keeps_text_marker_and_ref() -> None:
    content = build_initial_user_content("what is this?", ["/tmp/a.png"])

    assert content == [
        {"type": "text", "text": "what is this?\n[image:/tmp/a.png]"},
        {"type": "image_ref", "path": "/tmp/a.png"},
    ]
