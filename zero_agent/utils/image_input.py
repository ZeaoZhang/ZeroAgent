"""Build native image attachments for the first user message.

History stores a path reference, never image bytes. The active LLM session
expands the reference into a provider image block only at request time, so
long conversations do not re-count or persist base64 payloads.
"""

from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional


IMAGE_REF_TYPE = "image_ref"


def image_marker(path: str) -> str:
    """Return the text marker that lets a text-only model call the vision tool."""
    return f"[image:{path}]"


def build_initial_user_content(
    query: str,
    image_paths: Optional[Iterable[str]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Build block content for the first user turn.

    Returns ``None`` when no image paths are supplied so callers can keep the
    plain-string fast path. The text block keeps the existing ``[image:path]``
    convention as a fallback for text-only models; the session strips or
    expands the following ``image_ref`` parts according to backend capability.
    """
    paths = []
    for raw in image_paths or []:
        if raw is None:
            continue
        path = os.path.abspath(os.path.expanduser(str(raw)))
        if path and path not in paths:
            paths.append(path)
    if not paths:
        return None

    text = str(query or "")
    missing = [path for path in paths if path not in text]
    if missing:
        text = "\n".join([text, *[image_marker(path) for path in missing]])

    content: List[Dict[str, Any]] = [{"type": "text", "text": text}]
    content.extend({"type": IMAGE_REF_TYPE, "path": path} for path in paths)
    return content
