"""Dependency-boundary guards for the built-in extensions.

The channels package documents two tiers:

* library modules may only import stdlib / PyYAML / optional psutil and the
  extension-owned or explicitly shared packages;
* providers, ``common`` and ``shared`` are adapters that may import the kernel
  (``core.*`` / ``runners.*``) but never the frontend or business tool layers.

The browser extension owns its tool implementation and may use only the
extension API (``extensions.*``), the tool registry, kernel config/types and
shared utils.  It must never import ``zero_agent.tools.builtin.*`` (business
tool implementations) or ``zero_agent.frontends.*``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "zero_agent" / "extensions" / "builtin"
CHANNELS = PACKAGE / "channels"
BROWSER = PACKAGE / "browser_tools"
FORBIDDEN_FOR_BROWSER = ("zero_agent.frontends", "zero_agent.tools.builtin")

LIBRARY_MODULES = {
    "__init__",
    "spec",
    "registry",
    "control",
    "config",
    "panels",
    "service",
    "supervisor",
}
ALLOWED_LIBRARY_PREFIXES = (
    "zero_agent.extensions",
    "zero_agent.utils",
    "zero_agent.core.policy",
)
ALLOWED_LIBRARY_THIRD_PARTY = {"yaml", "psutil"}
FORBIDDEN_FOR_CHANNELS = ("zero_agent.frontends", "zero_agent.tools")
FORBIDDEN_FOR_BROWSER = ("zero_agent.frontends",)


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.append(node.module)
    return modules


def _is_allowed_library_import(module: str) -> bool:
    root = module.split(".", 1)[0]
    if root in sys.stdlib_module_names:
        return True
    if root in ALLOWED_LIBRARY_THIRD_PARTY:
        return True
    return module.startswith(ALLOWED_LIBRARY_PREFIXES)


def test_channels_library_modules_only_use_the_documented_layers() -> None:
    violations: dict[str, list[str]] = {}
    for path in sorted(CHANNELS.glob("*.py")):
        if path.stem not in LIBRARY_MODULES:
            continue
        bad = [name for name in _imports(path) if not _is_allowed_library_import(name)]
        if bad:
            violations[path.name] = bad
    assert violations == {}


def test_channels_boundary_modules_never_import_frontends_or_tools() -> None:
    violations: dict[str, list[str]] = {}
    for path in sorted(CHANNELS.rglob("*.py")):
        if path.stem in LIBRARY_MODULES and path.parent == CHANNELS:
            continue
        bad = [
            name
            for name in _imports(path)
            if name.startswith(FORBIDDEN_FOR_CHANNELS)
        ]
        if bad:
            violations[str(path.relative_to(ROOT))] = bad
    assert violations == {}


def test_browser_extension_owns_its_tools_without_business_layers() -> None:
    violations: dict[str, list[str]] = {}
    for path in sorted(BROWSER.glob("*.py")):
        bad = [name for name in _imports(path) if name.startswith(FORBIDDEN_FOR_BROWSER)]
        if bad:
            violations[path.name] = bad
    assert violations == {}


def test_browser_tool_module_uses_the_extension_api_not_business_imports() -> None:
    imports = _imports(BROWSER / "web.py")

    assert "zero_agent.tools.registry" in imports
    assert not any(name.startswith("zero_agent.tools.builtin") for name in imports)
