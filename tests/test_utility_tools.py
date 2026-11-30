"""Tests for find/read_doc/fetch/web_search global tools."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from zero_agent.core.config import AgentConfig
from zero_agent.tools.builtin import utility


def _config(tmp_path: Path) -> AgentConfig:
    return AgentConfig(
        workspace_dir=str(tmp_path / "ws"),
        memory_dir=str(tmp_path / "mem"),
    )


def test_find_globs_and_searches_content(tmp_path: Path) -> None:
    config = _config(tmp_path)
    workspace = Path(config.workspace_dir)
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "a.py").write_text("first\nneedle here\n", encoding="utf-8")
    (workspace / "src" / "b.txt").write_text("needle too\n", encoding="utf-8")

    globbed = utility._find({"path": ".", "pattern": "**/*.py"}, config)
    assert globbed["status"] == "success"
    assert [item["relative"] for item in globbed["matches"]] == ["src/a.py"]

    searched = utility._find(
        {"path": ".", "pattern": "*.py", "content": "needle"}, config,
    )
    assert searched["count"] == 1
    assert searched["matches"][0]["line"] == 2
    assert "needle" in searched["matches"][0]["text"]


def test_read_doc_text_csv_and_html(tmp_path: Path) -> None:
    config = _config(tmp_path)
    workspace = Path(config.workspace_dir)
    workspace.mkdir(parents=True)
    (workspace / "a.txt").write_text("hello", encoding="utf-8")
    (workspace / "a.csv").write_text("name,age\nAlice,30\n", encoding="utf-8")
    (workspace / "a.html").write_text(
        "<h1>Title</h1><script>ignore()</script><p>Body</p>", encoding="utf-8",
    )

    text = utility._read_doc({"path": "a.txt"}, config)
    assert text["content"] == "hello"

    csv_result = utility._read_doc({"path": "a.csv"}, config)
    assert "name\tage" in csv_result["content"]
    assert "Alice\t30" in csv_result["content"]

    html_result = utility._read_doc({"path": "a.html"}, config)
    assert "Title" in html_result["content"]
    assert "Body" in html_result["content"]
    assert "ignore" not in html_result["content"]


def _write_zip(path: Path, members: dict[str, str]) -> None:
    import zipfile

    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)


def test_parse_page_spec_open_ended_range() -> None:
    from zero_agent.utils.doc_extract import parse_page_spec

    assert parse_page_spec("1-", 5) == [0, 1, 2, 3, 4]


def test_read_doc_docx_fallback_without_python_docx(tmp_path: Path, monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "docx", None)
    path = tmp_path / "a.docx"
    _write_zip(path, {
        "word/document.xml": (
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Hello</w:t></w:r></w:p></w:body></w:document>"
        ),
    })

    text, meta = utility._extract_docx(str(path))

    assert "Hello" in text
    assert meta["backend"] == "zipfile"


def test_read_doc_xlsx_fallback_pads_sparse_columns(tmp_path: Path, monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "openpyxl", None)
    path = tmp_path / "a.xlsx"
    _write_zip(path, {
        "xl/worksheets/sheet1.xml": (
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row r="1">'
            '<c r="A1" t="inlineStr"><is><t>left</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>right</t></is></c>'
            "</row></sheetData></worksheet>"
        ),
    })

    text, meta = utility._extract_xlsx(str(path))

    assert text.splitlines()[0] == "left\t\tright"
    assert meta["backend"] == "zipfile"


def test_read_doc_pptx_fallback_without_python_pptx(tmp_path: Path, monkeypatch) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "pptx", None)
    path = tmp_path / "a.pptx"
    _write_zip(path, {
        "ppt/slides/slide1.xml": (
            '<sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<a:t>Slide text</a:t></sld>"
        ),
    })

    text, meta = utility._extract_pptx(str(path))

    assert "Slide text" in text
    assert meta["backend"] == "zipfile"


def test_extract_pdf_without_backend_raises_actionable_error(
    tmp_path: Path, monkeypatch,
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "pypdf", None)
    monkeypatch.setitem(sys.modules, "Quartz", None)
    path = tmp_path / "a.pdf"
    path.write_bytes(b"%PDF-1.4")

    with pytest.raises(RuntimeError, match="pypdf|Quartz"):
        utility._extract_pdf(str(path), None)


def test_fetch_returns_json_and_blocks_private_by_default(
    tmp_path: Path, monkeypatch,
) -> None:
    config = _config(tmp_path)

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/json; charset=utf-8"}
        content = b'{"ok": true, "value": 3}'
        encoding = "utf-8"

    captured = {}

    def fake_request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        return FakeResponse()

    monkeypatch.setattr(utility.requests, "request", fake_request)

    result = utility._fetch(
        {
            "url": "http://127.0.0.1:8080/api",
            "method": "POST",
            "json": {"x": 1},
            "allow_private": True,
        },
        config,
    )
    assert result["status"] == "success"
    assert result["json"] == {"ok": True, "value": 3}
    assert captured["method"] == "POST"
    assert captured["json"] == {"x": 1}

    with pytest.raises(ValueError, match="private/loopback"):
        utility._fetch({"url": "http://127.0.0.1:8080/api"}, config)


def test_web_search_uses_keyless_backend(tmp_path: Path, monkeypatch) -> None:
    """Without a Brave key the keyless chain is used and results are deduped."""
    config = _config(tmp_path)
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)

    def fake_anysearch(query, limit, timeout):
        return [
            {"title": "Title A", "url": "https://example.com/a", "snippet": "Snippet A"},
            # same URL, different anchor -> dropped as a duplicate
            {"title": "Dup A", "url": "https://example.com/a#x", "snippet": "dup"},
            {"title": "Title B", "url": "https://other.org/b", "snippet": "Snippet B"},
        ]

    monkeypatch.setattr(utility, "_search_anysearch", fake_anysearch)

    result = utility._web_search({"query": "test", "limit": 5}, config)

    assert result["status"] == "success"
    assert result["provider"] == "anysearch"
    assert result["results"] == [
        {"title": "Title A", "url": "https://example.com/a", "snippet": "Snippet A"},
        {"title": "Title B", "url": "https://other.org/b", "snippet": "Snippet B"},
    ]


def test_web_search_falls_back_and_reports_failure(tmp_path: Path, monkeypatch) -> None:
    """Every keyless backend failing must surface an error, never a fake success."""
    config = _config(tmp_path)
    monkeypatch.delenv("BRAVE_SEARCH_API_KEY", raising=False)

    def boom(query, limit, timeout):
        raise RuntimeError("backend down")

    monkeypatch.setattr(utility, "_search_anysearch", boom)
    monkeypatch.setattr(utility, "_search_exa_mcp", boom)

    result = utility._web_search({"query": "test", "limit": 3}, config)

    assert result["status"] == "error"
    assert "backend down" in result["msg"]


def test_web_search_prefers_brave_when_key_present(tmp_path: Path, monkeypatch) -> None:
    config = _config(tmp_path)
    monkeypatch.setenv("BRAVE_SEARCH_API_KEY", "secret")

    monkeypatch.setattr(
        utility, "_search_brave",
        lambda query, limit, timeout, key: [
            {"title": "Brave hit", "url": "https://brave.example/x", "snippet": "b"},
        ],
    )
    monkeypatch.setattr(
        utility, "_search_anysearch",
        lambda *a: pytest.fail("keyless chain must not run when Brave is configured"),
    )

    result = utility._web_search({"query": "test", "limit": 3}, config)

    assert result["status"] == "success"
    assert result["provider"] == "brave"


def test_fetch_decodes_utf8_without_charset(tmp_path: Path, monkeypatch) -> None:
    """A text/* body with no charset must not be decoded as latin-1."""
    config = _config(tmp_path)

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "text/plain"}
        content = "中文字符".encode("utf-8")

    monkeypatch.setattr(
        utility.requests, "request", lambda *a, **kw: FakeResponse(),
    )

    result = utility._fetch({"url": "https://example.com/x", "allow_private": True}, config)

    assert result["status"] == "success"
    assert result["text"] == "中文字符"


def test_fetch_revalidates_redirect_targets(tmp_path: Path, monkeypatch) -> None:
    """A public URL redirecting to loopback must be refused hop by hop."""
    config = _config(tmp_path)

    class FakeResponse:
        status_code = 302
        headers = {"location": "http://127.0.0.1:8080/secret"}
        content = b""

    monkeypatch.setattr(
        utility.requests, "request", lambda *a, **kw: FakeResponse(),
    )

    with pytest.raises(ValueError, match="private/loopback"):
        utility._fetch({"url": "https://example.com/start"}, config)


def test_fetch_saves_full_body_when_truncated_for_text(tmp_path: Path, monkeypatch) -> None:
    """save_to_file must contain every byte even when max_bytes caps the text."""
    config = _config(tmp_path)
    body = b"x" * 5000

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/octet-stream"}
        content = body

    monkeypatch.setattr(
        utility.requests, "request", lambda *a, **kw: FakeResponse(),
    )

    result = utility._fetch(
        {
            "url": "https://example.com/big",
            "max_bytes": 1024,
            "save_to_file": "out.bin",
        },
        config,
    )

    assert result["status"] == "success"
    assert result["truncated"] is True
    assert result["saved"]["bytes"] == len(body)
    saved = Path(config.workspace_dir) / "out.bin"
    assert saved.stat().st_size == len(body)


def test_fetch_drops_credentials_on_cross_origin_redirect(
    tmp_path: Path, monkeypatch,
) -> None:
    """A redirect to another host must not carry the tool's credentials."""
    config = _config(tmp_path)
    calls = []

    class Redirect:
        status_code = 302
        headers = {"location": "https://1.1.1.1/final"}
        content = b""

    class Ok:
        status_code = 200
        headers = {"content-type": "text/plain"}
        content = b"ok"

    def fake_request(method, url, **kwargs):
        calls.append((url, dict(kwargs.get("headers") or {})))
        return Redirect() if url.endswith("/start") else Ok()

    monkeypatch.setattr(utility.requests, "request", fake_request)

    result = utility._fetch(
        {
            "url": "https://93.184.216.34/start",
            "headers": {
                "Authorization": "Bearer SECRET",
                "Cookie": "sid=1",
                "X-Trace": "keep-me",
            },
        },
        config,
    )

    assert result["status"] == "success"
    assert result["url"] == "https://1.1.1.1/final"
    assert calls[0][1]["Authorization"] == "Bearer SECRET"
    assert calls[1][1] == {"X-Trace": "keep-me"}


def test_fetch_keeps_credentials_on_same_origin_redirect(
    tmp_path: Path, monkeypatch,
) -> None:
    config = _config(tmp_path)
    calls = []

    class Redirect:
        status_code = 302
        headers = {"location": "/final"}
        content = b""

    class Ok:
        status_code = 200
        headers = {"content-type": "text/plain"}
        content = b"ok"

    def fake_request(method, url, **kwargs):
        calls.append((url, dict(kwargs.get("headers") or {})))
        return Redirect() if url.endswith("/start") else Ok()

    monkeypatch.setattr(utility.requests, "request", fake_request)

    result = utility._fetch(
        {
            "url": "https://93.184.216.34/start",
            "headers": {"Authorization": "Bearer SECRET"},
        },
        config,
    )

    assert result["status"] == "success"
    assert calls[1][1]["Authorization"] == "Bearer SECRET"


def test_fetch_stops_after_redirect_limit(
    tmp_path: Path, monkeypatch,
) -> None:
    config = _config(tmp_path)
    calls = []

    class Looping:
        status_code = 302
        headers = {"location": "https://93.184.216.34/loop"}
        content = b""

    def fake_request(method, url, **kwargs):
        calls.append(url)
        return Looping()

    monkeypatch.setattr(utility.requests, "request", fake_request)

    result = utility._fetch({"url": "https://93.184.216.34/loop"}, config)

    assert result["status"] == "error"
    assert "redirects" in result["msg"]
    assert len(calls) == utility._MAX_REDIRECTS + 1


def test_fetch_refuses_oversized_save(
    tmp_path: Path, monkeypatch,
) -> None:
    """save_to_file writes the full body, so it needs a hard ceiling."""
    config = _config(tmp_path)
    monkeypatch.setattr(utility, "_MAX_SAVE_BYTES", 2048)

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "application/octet-stream"}
        content = b"x" * 4096

    monkeypatch.setattr(
        utility.requests, "request", lambda *a, **kw: FakeResponse(),
    )

    result = utility._fetch(
        {"url": "https://93.184.216.34/big", "save_to_file": "big.bin"},
        config,
    )

    assert result["status"] == "error"
    assert "save limit" in result["msg"]
    assert not (Path(config.workspace_dir) / "big.bin").exists()


def test_exa_mcp_parses_multiline_sse_payload(monkeypatch) -> None:
    """Exa sends one data frame with raw newlines and no charset."""
    body = (
        'event: message\n'
        'data: {"result":{"content":[{"type":"text","text":"Title: 上海天气\n'
        'URL: https://example.com/weather\n'
        'Highlights:\n晴，12℃"}]},"jsonrpc":"2.0"}\n'
    )

    class FakeResponse:
        content = body.encode("utf-8")

        def raise_for_status(self):
            return None

    monkeypatch.setattr(
        utility.requests, "post", lambda *args, **kwargs: FakeResponse(),
    )

    results = utility._search_exa_mcp("上海", 3, 5)

    assert results == [{
        "title": "上海天气",
        "url": "https://example.com/weather",
        "snippet": "晴，12℃",
    }]
