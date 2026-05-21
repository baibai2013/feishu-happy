"""Tool implementations exposed by feishu_happy.mcp_server / MCP 工具体.

Task 6 wires up only the empty TOOL_DEFS registry and three NotImplementedError
stubs. Tasks 7-9 will fill these with feishu_send_file / feishu_send_image /
feishu_list_inbox.
任务 6 只搭框架,任务 7-9 填充三个工具体.
"""
from __future__ import annotations

from mcp.types import Tool

# Will hold Tool() schema entries by tasks 7-9 / 任务 7-9 填充工具 schema.
TOOL_DEFS: list[Tool] = []


async def handle_send_file(client, chat_id: str, args: dict) -> str:
    """Will: upload a file path to feishu and post a file message / 任务 7."""
    raise NotImplementedError("feishu_send_file: implemented in task 7")


async def handle_send_image(client, chat_id: str, args: dict) -> str:
    """Will: upload + post an image message to chat_id / 任务 8."""
    raise NotImplementedError("feishu_send_image: implemented in task 8")


async def handle_list_inbox(client, chat_id: str, args: dict) -> str:
    """Will: list recent files in inbox_store INBOX_ROOT / 任务 9."""
    raise NotImplementedError("feishu_list_inbox: implemented in task 9")
