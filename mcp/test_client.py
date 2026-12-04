"""Test client: spawn the MCP server via stdio, list tools, run a search."""

import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    env = dict(os.environ)
    env.setdefault("API_URL", "http://api:8000")
    params = StdioServerParameters(command=sys.executable, args=["server.py"], env=env)

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            tools = await session.list_tools()
            print("TOOLS:", [tool.name for tool in tools.tools])

            health = await session.call_tool("health", {})
            print("HEALTH:", health.content[0].text)

            result = await session.call_tool(
                "search", {"query": "Haushalt 2026", "limit": 2})
            data = json.loads(result.content[0].text)
            print(f"SEARCH: count={data['count']} mode={data['mode']}")
            for hit in data["results"]:
                ctx = (hit.get("found_in") or [{}])[0]
                print(f"  [{hit['score']:.3f}] {hit['title']} | "
                      f"{ctx.get('committee')} | {ctx.get('meeting_date')}")


asyncio.run(main())
