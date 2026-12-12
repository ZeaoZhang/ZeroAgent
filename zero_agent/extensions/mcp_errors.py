"""MCP diagnostics whose identity survives reloading the MCP extension."""


class McpError(RuntimeError):
    """An operator-safe diagnostic that never contains server-supplied text."""
