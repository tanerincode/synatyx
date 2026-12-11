"""MCP smoke client: one context_store and one context_retrieve over streamable HTTP.

Usage (run inside the app image, which has the mcp SDK):
    python client.py <mcp-url> <admin-key> <project-slug>
Exit 0 only if both calls succeed and the retrieve returns the stored sentence.
"""

import asyncio
import sys

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

if len(sys.argv) != 4:
    sys.exit("usage: client.py <mcp-url> <admin-key> <project-slug>")
URL, KEY, PROJ = sys.argv[1:4]


async def main() -> bool:
    async with streamablehttp_client(URL, headers={"X-Auth-Key": KEY}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            a = await s.call_tool(
                "context_store",
                {
                    "user_id": "smoke",
                    "project": PROJ,
                    "session_id": PROJ,
                    "content": "The smoke test stores this sentence about zebras.",
                    "memory_layer": "L3",
                },
            )
            print("STORE isError=", a.isError, a.content[0].text[:200])
            b = await s.call_tool(
                "context_retrieve",
                {
                    "user_id": "smoke",
                    "project": PROJ,
                    "session_id": PROJ,
                    "query": "zebras",
                    "top_k": 3,
                },
            )
            t = b.content[0].text
            print("RETRIEVE isError=", b.isError, "hit=", "zebras" in t, t[:200])
            return not a.isError and not b.isError and "zebras" in t


sys.exit(0 if asyncio.run(main()) else 1)
