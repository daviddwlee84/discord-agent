"""The daemon's own calls to the tools service's memory tools.

The daemon mints a short-lived token with role ``daemon`` and the place's scope, so
notes it saves for a person (``/memory add``) and removals land exactly where the
command was used. Workers get role ``worker`` tokens and cannot do either.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from discord_agent.config import tools_url
from discord_agent_tools import auth

log = logging.getLogger(__name__)


class MemoryClientError(Exception):
    pass


async def call(tool: str, arguments: dict[str, Any], *, tier: str, scope: dict[str, str | None],
               sid: str = "daemon", timeout: float = 10.0, url: str | None = None) -> dict:
    token = auth.mint(auth.load_key(), tier, sid, ttl_s=300, role="daemon", scope=scope)
    try:
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"},
                                      timeout=httpx.Timeout(timeout))
        async with http, streamable_http_client(url or tools_url(), http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool, arguments)
    except Exception as error:  # noqa: BLE001 - network, protocol, server down
        raise MemoryClientError(f"tools service unreachable: {error}") from error
    text = next((c.text for c in result.content if getattr(c, "type", "") == "text"), "{}")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise MemoryClientError(f"unexpected reply: {text[:200]}") from error
    if isinstance(data, dict) and "error" in data:
        raise MemoryClientError(str(data["error"]))
    return data
