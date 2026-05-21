"""feishu-happy MCP server (stdio transport) / 飞书 MCP 工具服务器.

Run as `python -m feishu_happy.mcp_server`; pulled up by claude_runner via
--mcp-config. The Lark client is built from env vars on each tool call:
  FEISHU_HAPPY_APP_ID / FEISHU_HAPPY_APP_SECRET — Feishu app credentials
  FEISHU_HAPPY_CHAT_ID — current Claude session's chat_id

This server is stateless — main bridge crashing does not affect it, and
vice versa. No IPC back to the parent; all sends go through feishu_sdk.
此服务器无状态,主进程崩溃互不影响;所有飞书调用走 feishu_sdk,不走 IPC.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

import lark_oapi as lark
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from feishu_happy.tools.feishu_io_tools import (
    TOOL_DEFS,
    handle_list_inbox,
    handle_send_file,
    handle_send_image,
)

log = logging.getLogger("feishu_happy.mcp")

_SERVER = Server("feishu-happy")


def _make_client() -> lark.Client:
    """Build a fresh lark.Client from env vars on each call / 每次重建 client.

    Single-message latency tolerates client init; statelessness is more
    important than caching. Raises KeyError if env vars missing.
    单条消息延迟容忍 client 初始化;无状态优先于缓存.缺 env 抛 KeyError."""
    app_id = os.environ["FEISHU_HAPPY_APP_ID"]
    app_secret = os.environ["FEISHU_HAPPY_APP_SECRET"]
    return lark.Client.builder().app_id(app_id).app_secret(app_secret).build()


def _chat_id() -> str:
    """Return FEISHU_HAPPY_CHAT_ID env var, raise RuntimeError if unset."""
    cid = os.environ.get("FEISHU_HAPPY_CHAT_ID", "")
    if not cid:
        raise RuntimeError("FEISHU_HAPPY_CHAT_ID not set in MCP env")
    return cid


@_SERVER.list_tools()
async def list_tools() -> list[Tool]:
    """Expose the registry from feishu_io_tools to the MCP client."""
    return TOOL_DEFS


@_SERVER.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    """Route tool calls by name; isolate exceptions per-tool / 按名分发,异常隔离."""
    handlers = {
        "feishu_send_file": handle_send_file,
        "feishu_send_image": handle_send_image,
        "feishu_list_inbox": handle_list_inbox,
    }
    if name not in handlers:
        return [TextContent(type="text", text=f"unknown tool: {name}")]
    try:
        client = _make_client()
        chat_id = _chat_id()
        result = await handlers[name](client, chat_id, arguments)
        return [TextContent(type="text", text=str(result))]
    except Exception as exc:
        log.exception("MCP tool %s failed", name)
        return [TextContent(type="text", text=f"ERROR: {exc}")]


def build_mcp_config_dict(server_module: str = "feishu_happy.mcp_server") -> dict:
    """Build the dict claude_runner writes to its --mcp-config json file.

    chat_id and credentials are passed via env at spawn time, so this dict
    only carries the command + args. claude_runner injects env separately.
    chat_id 与凭据走 env,这里只写 command/args."""
    return {
        "mcpServers": {
            "feishu-happy": {
                "command": sys.executable,
                "args": ["-m", server_module],
            }
        }
    }


async def _main() -> None:
    """stdio_server context-manager + Server.run loop / stdio 主循环."""
    async with stdio_server() as (reader, writer):
        await _SERVER.run(reader, writer, _SERVER.create_initialization_options())


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(_main())
