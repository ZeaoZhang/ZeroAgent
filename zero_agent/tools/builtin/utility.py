"""General-purpose workspace, document, HTTP and search tools.

These are intentionally small, read-mostly primitives that complement the core
file tools and the optional browser bundle:

- find:   glob + content search across a workspace tree
- read_doc: extract text from PDF/Office/CSV/HTML/text documents
- fetch:  HTTP request with size/timeout/private-network guards
- web_search: keyless multi-engine search (AnySearch, Exa) with optional Brave API key
"""

from __future__ import annotations

import base64
import csv
import fnmatch
import ipaddress
import json
import os
import re
import socket
import sys
from html import unescape
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlparse

import requests

from zero_agent.core.config import AgentConfig
from zero_agent.tools.registry import ToolRegistry
from zero_agent.tools.builtin.file import resolve_file_path
from zero_agent.utils.doc_extract import extract_pdf_quartz, parse_page_spec
from zero_agent.utils.text import format_error

_SKIP_DIRS = {
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "dist", "build", "target",
}


def _t(zh: str, en: str, lang: str) -> str:
    return zh if lang == "zh" else en


def _clamp(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_text(value: Any, limit: int = 400) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit] + "..."


def _find(args: Dict[str, Any], config: AgentConfig) -> dict:
    root = resolve_file_path(str(args.get("path") or "."), config)
    if not os.path.isdir(root):
        return {"status": "error", "msg": f"not a directory: {root}"}
    pattern = str(args.get("pattern") or "*").strip()
    content = args.get("content")
    include_hidden = bool(args.get("include_hidden", False))
    max_results = _clamp(args.get("max_results"), 100, 1, 1000)
    regex: Optional[re.Pattern[str]] = None
    if content not in (None, ""):
        try:
            regex = re.compile(str(content), re.IGNORECASE)
        except re.error as exc:
            return {"status": "error", "msg": f"invalid content regex: {exc}"}

    def matches(name: str, rel: str) -> bool:
        if not pattern or pattern in {"*", "**", "**/*"}:
            return True
        if "/" in pattern or "\\" in pattern:
            return fnmatch.fnmatch(rel, pattern)
        return fnmatch.fnmatch(name, pattern)

    found: List[dict] = []
    scanned = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames
            if name not in _SKIP_DIRS and (include_hidden or not name.startswith("."))
        ]
        for name in filenames:
            if not include_hidden and name.startswith("."):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root)
            if not matches(name, rel):
                continue
            scanned += 1
            if regex is None:
                found.append({"path": full, "relative": rel})
            else:
                try:
                    if os.path.getsize(full) > 2 * 1024 * 1024:
                        continue
                    with open(full, "r", encoding="utf-8", errors="replace") as handle:
                        for lineno, line in enumerate(handle, 1):
                            if regex.search(line):
                                found.append({
                                    "path": full,
                                    "relative": rel,
                                    "line": lineno,
                                    "text": line.rstrip("\r\n")[:400],
                                })
                                if len(found) >= max_results:
                                    break
                except (OSError, UnicodeError):
                    continue
            if len(found) >= max_results:
                break
        if len(found) >= max_results:
            break
    return {
        "status": "success", "root": root, "pattern": pattern,
        "content": str(content) if content not in (None, "") else None,
        "scanned": scanned, "count": len(found), "matches": found,
        "truncated": len(found) >= max_results,
    }


class _HTMLText(HTMLParser):
    """Small, dependency-free HTML-to-text extractor."""

    def __init__(self) -> None:
        super().__init__()
        self.parts: List[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: List[tuple]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._skip += 1
        elif tag in {"p", "div", "li", "tr", "br", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._skip:
            self._skip -= 1
        elif tag in {"p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        return "\n".join(
            line.strip() for line in "".join(self.parts).splitlines() if line.strip()
        )


def _html_text(raw: str) -> str:
    parser = _HTMLText()
    parser.feed(raw)
    return parser.text()


def _extract_pdf(path: str, pages: Any) -> tuple[str, dict]:
    # 优先 pypdf（跨平台），不可用时回退 macOS 原生 Quartz（零依赖）
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError:
        PdfReader = None  # type: ignore

    if PdfReader is not None:
        reader = PdfReader(path)
        selected = parse_page_spec(pages, len(reader.pages))
        parts = []
        for index in selected:
            text = reader.pages[index].extract_text() or ""
            parts.append(f"--- page {index + 1} ---\n{text}")
        return "\n\n".join(parts), {
            "pages": [i + 1 for i in selected],
            "total_pages": len(reader.pages),
            "backend": "pypdf",
        }

    if sys.platform == "darwin":
        return extract_pdf_quartz(path, pages)

    raise RuntimeError(
        "PDF support requires pypdf; install zero-agent[docs]",
    )


def _extract_docx(path: str) -> tuple[str, dict]:
    try:
        from docx import Document  # type: ignore
    except ImportError:
        from zero_agent.utils.doc_extract import extract_docx as _fallback_docx

        return _fallback_docx(path)
    document = Document(path)
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:
        for row in table.rows:
            parts.append("\t".join(cell.text for cell in row.cells))
    return "\n".join(parts), {"paragraphs": len(document.paragraphs)}


def _extract_xlsx(path: str, max_rows: int = 2000) -> tuple[str, dict]:
    try:
        import openpyxl  # type: ignore
    except ImportError:
        from zero_agent.utils.doc_extract import extract_xlsx as _fallback_xlsx

        return _fallback_xlsx(path, max_rows)
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    parts = []
    rows_seen = 0
    for sheet in workbook.worksheets:
        parts.append(f"--- sheet: {sheet.title} ---")
        for row in sheet.iter_rows(values_only=True):
            rows_seen += 1
            if rows_seen > max_rows:
                break
            parts.append("\t".join("" if cell is None else str(cell) for cell in row))
        if rows_seen > max_rows:
            break
    workbook.close()
    return "\n".join(parts), {"rows": min(rows_seen, max_rows)}


def _extract_pptx(path: str) -> tuple[str, dict]:
    try:
        from pptx import Presentation  # type: ignore
    except ImportError:
        from zero_agent.utils.doc_extract import extract_pptx as _fallback_pptx

        return _fallback_pptx(path)
    presentation = Presentation(path)
    parts = []
    for index, slide in enumerate(presentation.slides, 1):
        parts.append(f"--- slide {index} ---")
        for shape in slide.shapes:
            text = getattr(shape, "text", "")
            if text:
                parts.append(text)
    return "\n".join(parts), {"slides": len(presentation.slides)}


def _read_doc(args: Dict[str, Any], config: AgentConfig) -> dict:
    path = resolve_file_path(str(args.get("path") or ""), config)
    if not os.path.isfile(path):
        return {"status": "error", "msg": f"file not found: {path}"}
    max_chars = _clamp(args.get("max_chars"), 20000, 1000, 200000)
    suffix = os.path.splitext(path)[1].lower()
    meta: dict = {}
    if suffix == ".pdf":
        content, meta = _extract_pdf(path, args.get("pages"))
    elif suffix == ".docx":
        content, meta = _extract_docx(path)
    elif suffix in {".xlsx", ".xlsm"}:
        content, meta = _extract_xlsx(path)
    elif suffix == ".pptx":
        content, meta = _extract_pptx(path)
    elif suffix in {".html", ".htm"}:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            content = _html_text(handle.read())
    elif suffix == ".csv":
        rows = []
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
            for row in csv.reader(handle):
                rows.append("\t".join(row))
                if len(rows) >= 2000:
                    break
        content = "\n".join(rows)
        meta = {"rows": len(rows)}
    else:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError as exc:
            return {"status": "error", "msg": str(exc)}
        if "\x00" in content[:4096]:
            return {
                "status": "error",
                "msg": "binary file; use a format-specific reader or code_run",
            }
        meta = {"format": "text"}
    truncated = len(content) > max_chars
    if truncated:
        content = content[:max_chars] + "\n...[truncated]"
    return {
        "status": "success", "path": path, "format": suffix.lstrip(".") or "text",
        "chars": len(content), "truncated": truncated, "content": content,
        **meta,
    }


def _guard_url(url: str, allow_private: bool) -> None:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("url must be an absolute http(s) URL")
    if allow_private:
        return
    host = parsed.hostname
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        infos = socket.getaddrinfo(host, None)
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    for address in addresses:
        if (
            address.is_private or address.is_loopback or address.is_link_local
            or address.is_reserved or address.is_multicast
        ):
            raise ValueError(
                "private/loopback address blocked; pass allow_private=true only "
                "for trusted internal APIs",
            )


def _decode_text(content: bytes, content_type: str) -> str:
    """Decode a body without trusting ambiguous transport defaults.

    requests falls back to ISO-8859-1 for text/* that carries no charset,
    which mangles UTF-8 and GBK pages, so try the declared charset first and
    then the two encodings that actually cover Chinese sites.
    """
    candidates: List[str] = []
    match = re.search(r"charset=[\"']?([\w-]+)", content_type or "", re.I)
    if match:
        candidates.append(match.group(1))
    candidates.extend(["utf-8", "gb18030"])
    for encoding in candidates:
        try:
            return content.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return content.decode("utf-8", errors="replace")


_REDIRECT_CODES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 5
_MAX_SAVE_BYTES = 64 * 1024 * 1024
_CREDENTIAL_HEADERS = {"authorization", "cookie", "proxy-authorization"}


def _origin(url: str) -> tuple[str, str]:
    """Scheme and host, used to detect a redirect that leaves the origin."""
    parsed = urlparse(url)
    return (parsed.scheme.lower(), parsed.netloc.lower())


def _fetch(args: Dict[str, Any], config: AgentConfig) -> dict:
    url = str(args.get("url") or "").strip()
    allow_private = bool(args.get("allow_private", False))
    _guard_url(url, allow_private)
    method = str(args.get("method") or "GET").upper()
    headers = args.get("headers") or {}
    if not isinstance(headers, dict):
        return {"status": "error", "msg": "headers must be an object"}
    body = args.get("body")
    json_payload = args.get("json")
    if body is not None and json_payload is not None:
        return {"status": "error", "msg": "body and json are mutually exclusive"}
    timeout = _clamp(args.get("timeout_seconds"), 20, 1, 120)
    max_bytes = _clamp(args.get("max_bytes"), 1_000_000, 1024, 10_000_000)
    text_limit = _clamp(args.get("text_limit"), 100_000, 1000, 1_000_000)
    save_to_file = args.get("save_to_file")
    if save_to_file:
        save_to_file = resolve_file_path(str(save_to_file), config)

    # Redirects are followed by hand so every hop passes the SSRF guard;
    # requests' allow_redirects=True would happily land on a private address.
    current_url = url
    response = None
    for _hop in range(_MAX_REDIRECTS + 1):
        response = requests.request(
            method, current_url, headers=headers,
            data=body if body is not None else None,
            json=json_payload if json_payload is not None else None,
            timeout=timeout, allow_redirects=False,
        )
        location = (
            response.headers.get("location")
            if response.status_code in _REDIRECT_CODES else None
        )
        if not location:
            break
        next_url = urljoin(current_url, location)
        if _origin(next_url) != _origin(current_url):
            # requests strips Authorization when a redirect changes host; this
            # hand-rolled loop must do the same, or a public URL could bounce
            # the tool to an attacker host and collect its bearer token.
            headers = {
                key: value
                for key, value in headers.items()
                if str(key).lower() not in _CREDENTIAL_HEADERS
            }
        current_url = next_url
        _guard_url(current_url, allow_private)
        if response.status_code == 303 or (
            response.status_code in {301, 302} and method == "POST"
        ):
            method, body, json_payload = "GET", None, None
    else:
        return {
            "status": "error",
            "msg": f"stopped after {_MAX_REDIRECTS} redirects (last: {current_url})",
        }

    raw = response.content or b""
    truncated = len(raw) > max_bytes
    if truncated and not save_to_file:
        return {
            "status": "error",
            "msg": f"response is {len(raw)} bytes, exceeds max_bytes={max_bytes}; pass save_to_file",
            "status_code": response.status_code,
        }
    content_type = response.headers.get("content-type", "")
    saved = None
    if save_to_file:
        if len(raw) > _MAX_SAVE_BYTES:
            return {
                "status": "error",
                "msg": (
                    f"response is {len(raw)} bytes, exceeds the "
                    f"{_MAX_SAVE_BYTES}-byte save limit"
                ),
                "status_code": response.status_code,
            }
        os.makedirs(os.path.dirname(str(save_to_file)) or ".", exist_ok=True)
        # A saved file is meant to be complete, so it is never capped.
        with open(str(save_to_file), "wb") as handle:
            handle.write(raw)
        saved = {"path": os.path.abspath(str(save_to_file)), "bytes": len(raw)}
    payload = raw[:max_bytes]
    result: dict = {
        "status": "success", "url": current_url, "status_code": response.status_code,
        "content_type": content_type, "bytes": len(raw),
        "truncated": truncated, "saved": saved,
    }
    is_text = content_type.startswith("text/") or any(
        marker in content_type for marker in ("json", "xml", "javascript", "x-www-form-urlencoded")
    )
    if is_text:
        text = _decode_text(payload, content_type)
        if len(text) > text_limit:
            text = text[:text_limit]
            result["text_truncated"] = True
        result["text"] = text
        if "json" in content_type:
            try:
                result["json"] = json.loads(text)
            except ValueError:
                pass
    elif not save_to_file:
        result["content_base64"] = base64.b64encode(payload).decode("ascii")
    return result


_BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"
_ANYSEARCH_URL = "https://api.anysearch.com/v1/search"
_EXA_MCP_URL = "https://mcp.exa.ai/mcp"

_TWO_PART_SUFFIXES = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn",
    "com.hk", "net.hk", "org.hk", "edu.hk", "gov.hk",
    "com.tw", "org.tw", "net.tw", "edu.tw", "gov.tw",
    "co.jp", "or.jp", "ne.jp", "co.uk", "org.uk", "ac.uk",
}


def _plain_text(value: Any, limit: int = 400) -> str:
    """Strip markup and collapse whitespace in a search title or snippet."""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", str(value or ""))
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return _safe_text(unescape(text), limit)


def _json_objects(text: str) -> List[dict]:
    """Extract JSON objects from a body that may wrap them in SSE framing.

    Exa answers with one ``data:`` frame whose JSON spans physical lines and
    keeps raw newlines inside strings, so a per-line ``json.loads`` never
    parses. Scanning with a lenient decoder handles both plain JSON and that
    framing without guessing where a frame ends.
    """
    decoder = json.JSONDecoder(strict=False)
    objects: List[dict] = []
    index = 0
    while True:
        start = text.find("{", index)
        if start < 0:
            return objects
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        if isinstance(value, dict):
            objects.append(value)
        index = end


def _search_domain(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _TWO_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def _dedupe_results(items: List[dict], limit: int, per_domain: int = 2) -> List[dict]:
    """Drop repeated URLs and keep one site from filling the whole result set."""
    seen: set = set()
    per: Dict[str, int] = {}
    out: List[dict] = []
    for item in items:
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        if not url.startswith(("http://", "https://")) or not title:
            continue
        key = url.split("#")[0].rstrip("/")
        if key in seen:
            continue
        domain = _search_domain(url)
        if per.get(domain, 0) >= per_domain:
            continue
        seen.add(key)
        per[domain] = per.get(domain, 0) + 1
        out.append({"title": title, "url": url, "snippet": item.get("snippet", "")})
        if len(out) >= limit:
            break
    return out


def _search_brave(query: str, limit: int, timeout: int, key: str) -> List[dict]:
    response = requests.get(
        _BRAVE_SEARCH_URL,
        params={"q": query, "count": limit},
        headers={"Accept": "application/json", "X-Subscription-Token": key},
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    return [
        {
            "title": _plain_text(item.get("title"), 200),
            "url": str(item.get("url") or ""),
            "snippet": _plain_text(item.get("description")),
        }
        for item in ((payload.get("web") or {}).get("results") or [])[:limit]
    ]


def _search_anysearch(query: str, limit: int, timeout: int) -> List[dict]:
    """AnySearch: keyless JSON API with the best Chinese recall of the free options."""
    response = requests.post(
        _ANYSEARCH_URL,
        json={"query": query, "max_results": max(limit, 5)},
        headers={"Accept": "application/json, text/event-stream"},
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") not in (0, None):
        raise RuntimeError(f"anysearch returned code {payload.get('code')}")
    rows = ((payload.get("data") or {}).get("results")) or []
    return [
        {
            "title": _plain_text(row.get("title"), 200),
            "url": str(row.get("url") or ""),
            "snippet": _plain_text(row.get("snippet") or row.get("content")),
        }
        for row in rows[:limit]
    ]


def _search_exa_mcp(query: str, limit: int, timeout: int) -> List[dict]:
    """Exa's public MCP endpoint; anonymous use returns highlight text."""
    response = requests.post(
        _EXA_MCP_URL,
        json={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {
                "name": "web_search_exa",
                "arguments": {"query": query, "numResults": max(limit, 5)},
            },
        },
        headers={"Accept": "application/json, text/event-stream"},
        timeout=timeout,
    )
    response.raise_for_status()
    # The event-stream content type carries no charset, so ``response.text``
    # falls back to ISO-8859-1 and mangles every non-ASCII title/snippet.
    text = response.content.decode("utf-8", "replace")
    blocks: List[str] = []
    for envelope in _json_objects(text):
        error = envelope.get("error")
        if isinstance(error, dict) and error:
            raise RuntimeError(
                str(error.get("message") or "exa_mcp returned an error")
            )
        result = envelope.get("result")
        if not isinstance(result, dict):
            continue
        if result.get("isError"):
            raise RuntimeError("exa_mcp reported a tool error")
        for block in result.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                blocks.append(str(block.get("text") or ""))
    if not blocks:
        raise RuntimeError("exa_mcp returned no content")
    results: List[dict] = []
    # Records look like: Title: ... / URL: ... / Published: ... / Highlights: ...
    for chunk in re.split(r"\n(?=Title:)", "\n".join(blocks)):
        title = re.search(r"Title:\s*(.+)", chunk)
        url = re.search(r"URL:\s*(https?://\S+)", chunk)
        if not (title and url):
            continue
        highlights = re.search(r"Highlights:\s*(.*)", chunk, re.S)
        results.append({
            "title": _plain_text(title.group(1), 200),
            "url": url.group(1).strip(),
            "snippet": _plain_text(highlights.group(1) if highlights else ""),
        })
    return results


def _web_search(args: Dict[str, Any], config: AgentConfig) -> dict:
    query = str(args.get("query") or "").strip()
    if not query:
        return {"status": "error", "msg": "query is required"}
    limit = _clamp(args.get("limit"), 5, 1, 20)
    timeout = _clamp(args.get("timeout_seconds"), 15, 1, 60)
    brave_key = os.environ.get("BRAVE_SEARCH_API_KEY", "").strip()

    chain: List[tuple] = []
    if brave_key:
        chain.append(("brave", lambda: _search_brave(query, limit, timeout, brave_key)))
    chain.append(("anysearch", lambda: _search_anysearch(query, limit, timeout)))
    chain.append(("exa_mcp", lambda: _search_exa_mcp(query, limit, timeout)))

    attempts: List[str] = []
    for provider, run in chain:
        try:
            results = _dedupe_results(run(), limit)
        except Exception as exc:  # noqa: BLE001 - surfaced per provider below
            attempts.append(f"{provider}: {format_error(exc)}")
            continue
        if results:
            return {
                "status": "success", "query": query,
                "provider": provider, "results": results,
            }
        attempts.append(f"{provider}: no usable results")
    return {
        "status": "error",
        "msg": "all search providers failed: " + "; ".join(attempts),
        "query": query,
        "attempts": attempts,
    }


def _handler_for(name: str, fn: Any):
    def handler(args: Dict[str, Any], _response: Any, _handler: Any):
        yield f"[{name}] running ...\n"
        try:
            return fn(args)
        except Exception as exc:  # noqa: BLE001 - tool errors are model-visible
            return {"status": "error", "msg": format_error(exc)}
    return handler


def register_utility_tools(registry: ToolRegistry, config: AgentConfig) -> None:
    """Register find/read_doc/fetch/web_search."""
    from zero_agent.tools.registry import ToolDefinition

    lang = config.resolved_tool_language

    registry.register(ToolDefinition(
        name="find",
        description=_t(
            "在 workspace 中按 glob 查找文件，或按正则搜索文件内容；返回路径、行号和命中行。"
            "适合不知道文件位置时先定位，再用 file_read 阅读。",
            "Find files by glob or search file contents by regex in the workspace; returns "
            "paths, line numbers and matching lines. Use before file_read when the path is unknown.",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": _t("搜索根目录，默认当前目录", "Search root; defaults to current directory", lang)},
                "pattern": {"type": "string", "description": _t("glob，如 **/*.py；默认 *", "Glob, e.g. **/*.py; defaults to *", lang)},
                "content": {"type": "string", "description": _t("内容正则；提供后返回命中行", "Content regex; returns matching lines", lang)},
                "max_results": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 100, "description": _t("最多返回条数", "Maximum results", lang)},
                "include_hidden": {"type": "boolean", "description": _t("包含隐藏目录/文件", "Include hidden paths", lang)},
            },
        },
        handler=_handler_for("find", lambda args: _find(args, config)),
        evidence_kind="read",
        category="file",
        effects=("read",),
    ))

    registry.register(ToolDefinition(
        name="read_doc",
        description=_t(
            "读取文本、HTML、CSV、PDF、DOCX、XLSX 或 PPTX 并提取纯文本；PDF 可用 pages 选择页范围。"
            "PDF/Office 需要安装 zero-agent[docs]。",
            "Read text, HTML, CSV, PDF, DOCX, XLSX or PPTX and extract plain text; PDFs accept "
            "a page range. PDF/Office formats require zero-agent[docs].",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": _t("文档路径（相对路径基于 workspace）", "Document path (relative paths use workspace)", lang)},
                "pages": {"type": "string", "description": _t("PDF 页范围，如 1-5,8；默认前 20 页", "PDF pages, e.g. 1-5,8; defaults to first 20", lang)},
                "max_chars": {"type": "integer", "minimum": 1000, "maximum": 200000, "default": 20000, "description": _t("最大返回字符数", "Maximum returned characters", lang)},
            },
            "required": ["path"],
        },
        handler=_handler_for("read_doc", lambda args: _read_doc(args, config)),
        evidence_kind="read",
        category="file",
        effects=("read",),
    ))

    registry.register(ToolDefinition(
        name="fetch",
        description=_t(
            "发送 HTTP 请求并返回状态、响应头和文本/JSON。默认拒绝私网/回环地址；"
            "二进制或大响应请传 save_to_file。适合 API、文档和公开资源，不适合需要登录态的页面。",
            "Send an HTTP request and return status, headers and text/JSON. Private/loopback "
            "addresses are blocked by default; pass save_to_file for binary or large responses. "
            "For logged-in pages use the browser tools.",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": _t("http(s) URL", "http(s) URL", lang)},
                "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"], "default": "GET"},
                "headers": {"type": "object", "additionalProperties": {"type": "string"}, "description": _t("请求头", "Request headers", lang)},
                "body": {"type": "string", "description": _t("原始请求体", "Raw request body", lang)},
                "json": {"type": "object", "description": _t("JSON 请求体", "JSON request body", lang)},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 120, "default": 20},
                "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 10000000, "default": 1000000},
                "text_limit": {"type": "integer", "minimum": 1000, "maximum": 1000000, "default": 100000},
                "save_to_file": {"type": "string", "description": _t("保存响应体到文件", "Save response body to a file", lang)},
                "allow_private": {"type": "boolean", "description": _t("允许访问私网/回环地址", "Allow private/loopback addresses", lang)},
            },
            "required": ["url"],
        },
        handler=_handler_for("fetch", lambda args: _fetch(args, config)),
        evidence_kind="web",
        category="web",
        effects=("network", "write"),
        write_path_keys=("save_to_file",),
        optional_write_paths=True,
    ))

    registry.register(ToolDefinition(
        name="web_search",
        description=_t(
            "搜索网页。免 key 通道优先（AnySearch，失败自动回退 Exa MCP），"
            "配置 BRAVE_SEARCH_API_KEY 后使用 Brave Search API。"
            "返回标题、URL 和摘要，不抓取页面正文。",
            "Search the web via keyless backends (AnySearch, falling back to Exa MCP), or the "
            "Brave Search API when BRAVE_SEARCH_API_KEY is set. Returns titles, URLs and "
            "snippets; it does not fetch pages.",
            lang,
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": _t("搜索关键词", "Search query", lang)},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 5, "description": _t("返回结果数", "Number of results", lang)},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 60, "default": 15},
            },
            "required": ["query"],
        },
        handler=_handler_for("web_search", lambda args: _web_search(args, config)),
        evidence_kind="web",
        category="web",
        effects=("network",),
    ))
