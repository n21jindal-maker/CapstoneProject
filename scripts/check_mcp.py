#!/usr/bin/env python
"""
check_mcp.py — read-only connectivity check for the Workspace MCP server (tasks 2.10 and 2.11).

Opens an SSE session, lists the server's tools and checks that the ones this project needs are there
and that the one it must never use is only reported, not called. Writes nothing to Google.

    python scripts/check_mcp.py
    python scripts/check_mcp.py --url http://localhost:3055/mcp/sse
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

os.environ.setdefault("DISABLE_SQLALCHEMY_CEXT_RUNTIME", "1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.mcp_integrations.workspace_mcp import (  # noqa: E402
    ALLOWED_TOOLS,
    TOOL_GMAIL_SEND,
    McpTransportError,
    WorkspaceMcpClient,
)


async def main(url: str | None) -> int:
    client = WorkspaceMcpClient(url)
    if not client.configured:
        print("MCP_SERVER_URL is not set (put the server's /mcp/sse URL in .env, or pass --url).")
        return 1
    try:
        names = await client.list_tool_names()
    except McpTransportError as exc:
        print(f"Could not reach the MCP server: {exc}")
        print(
            "Check the URL (it must end in /mcp/sse), that the Railway service is running and has a"
        )
        print("public domain, and that the port is not part of the URL (Railway serves 443).")
        return 2
    print("Server tools:", ", ".join(names))
    missing = sorted(ALLOWED_TOOLS - set(names))
    if missing:
        print("Missing tools this project needs:", ", ".join(missing))
        return 3
    note = (
        " (present on the server; this project never calls it)" if TOOL_GMAIL_SEND in names else ""
    )
    print(f"OK: {', '.join(sorted(ALLOWED_TOOLS))} are available{note}.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--url", help="override MCP_SERVER_URL")
    sys.exit(asyncio.run(main(ap.parse_args().url)))
