"""ZeroAgent desktop launcher wrapping the shared Web2 frontend with pywebview."""

from __future__ import annotations

import contextlib
import os
import signal
import sys
import threading
import urllib.parse
from concurrent.futures import Future


HOST = os.environ.get("BRIDGE_HOST", "127.0.0.1")
PORT = int(os.environ.get("BRIDGE_PORT", "14168"))


def _bridge_url() -> str:
    url_host = f"[{HOST}]" if ":" in HOST and not HOST.startswith("[") else HOST
    return f"http://{url_host}:{PORT}/"


def _window_url(base_url: str, token: str) -> str:
    return f"{base_url}#token={urllib.parse.quote(token, safe='')}"


def _run_bridge(ready: Future[str]) -> None:
    try:
        from zero_agent.frontends.desktop_bridge import run_bridge

        run_bridge(HOST, PORT, on_ready=ready.set_result)
    except Exception as exc:
        if ready.done():
            raise
        ready.set_exception(exc)


def main() -> None:
    try:
        import webview
    except ImportError:
        print("[Error] pywebview not installed. Install with: pip install 'zero-agent[ui]'")
        print("Alternatively run: python -m zero_agent.frontends.desktop_bridge")
        sys.exit(1)
    base_url = _bridge_url()

    ready = Future[str]()
    threading.Thread(target=_run_bridge, args=(ready,), daemon=True).start()
    try:
        token = ready.result(timeout=30)
    except Exception:
        print("[Error] Web2 could not start. Check the configured host, port and dependencies.",
              file=sys.stderr)
        raise SystemExit(1) from None

    webview.create_window(
        title="ZeroAgent",
        url=_window_url(base_url, token),
        width=1200,
        height=800,
        min_size=(800, 600),
    )
    webview.start()

    with contextlib.suppress(Exception):
        os.kill(os.getpid(), signal.SIGINT)


if __name__ == "__main__":
    main()
