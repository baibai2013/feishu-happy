"""Tool implementations exposed by feishu_happy.mcp_server / MCP 工具体.

Each handler is a thin async wrapper around feishu_sdk plus path/size/ext
validation. SDK calls are sync, so we hop to a thread via asyncio.to_thread.
每个 handler 只做校验 + 转发 SDK,SDK 是同步,async 这里仅为 MCP 协议要求.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from mcp.types import Tool

from feishu_happy import feishu_sdk

# Allowlist for feishu_send_file. Mirrors common doc/code/archive/media types
# we expect Claude to want to ship to Feishu. Keep frozen — adding new types is
# an explicit decision, not a default-on growth.
# 发送文件后缀白名单,扩展需显式审批.
SEND_FILE_ALLOWED_EXTS: frozenset[str] = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".ppt", ".pptx",
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml",
    ".py", ".js", ".ts", ".tsx", ".html", ".css",
    ".zip", ".tar", ".gz", ".log",
    ".mp4", ".mov", ".opus",
})

# Deny-list takes priority over allowlist — secrets must never leak even if a
# config accidentally lists them.
# 黑名单优先于白名单,防止误配置导致密钥泄漏.
SEND_FILE_DENY_EXTS: frozenset[str] = frozenset({
    ".env", ".pem", ".key", ".p12", ".pfx", ".sqlite", ".db",
})

# Feishu file message hard cap is 30 MiB. Stay safely under it.
# 飞书文件消息上限 30 MiB.
_SEND_FILE_MAX = 30 * 1024 * 1024


def _validate_send_file_path(path_str: str) -> tuple[Path | None, str | None]:
    """Validate a path for feishu_send_file / 文件发送路径校验.

    Returns (Path, None) on success, (None, error_message) on failure.
    Why: keeping all validation in one place lets the handler stay short and
    keeps tests focused on rules rather than dispatch.
    集中校验:绝对路径 → is_file → 黑名单 → 白名单 → 非空 → ≤30MiB.
    """
    if not path_str:
        return None, "path is empty"
    p = Path(path_str)
    if not p.is_absolute():
        return None, f"path must be absolute: {path_str}"
    if not p.is_file():
        return None, f"not a regular file: {path_str}"
    ext = p.suffix.lower()
    if ext in SEND_FILE_DENY_EXTS:
        return None, f"extension {ext!r} is on the deny-list"
    if ext not in SEND_FILE_ALLOWED_EXTS:
        return None, f"extension {ext!r} is not on the allowlist"
    size = p.stat().st_size
    if size <= 0:
        return None, f"file is empty: {path_str}"
    if size > _SEND_FILE_MAX:
        mb = size / (1024 * 1024)
        return None, f"file is {mb:.1f} MiB, over the 30MB feishu cap"
    return p, None


async def handle_send_file(client, chat_id: str, args: dict) -> str:
    """Validate args and forward to feishu_sdk.send_file_msg / 校验后转发 SDK.

    args:
      path:    absolute path string (required)
      caption: optional caption forwarded to the file message body
    Returns "ok" on success, "ERROR: ..." on validation or SDK failure.
    """
    path_str = (args or {}).get("path", "")
    caption = (args or {}).get("caption")
    p, err = _validate_send_file_path(path_str)
    if err is not None or p is None:
        return f"ERROR: {err}"
    try:
        ok = await asyncio.to_thread(
            feishu_sdk.send_file_msg, client, chat_id, str(p), caption,
        )
    except Exception as exc:  # SDK threw — bubble up as MCP error string
        return f"ERROR: feishu SDK raised: {exc}"
    if not ok:
        return "ERROR: feishu API rejected the upload"
    return "ok"


# ── feishu_send_image ─────────────────────────────────────────────────────────

# Image-only allowlist: feishu_send_image is meant for screenshots and chart
# exports; arbitrary "stream" formats go through feishu_send_file instead.
# 图片消息的白名单严格限制在常见图片后缀.
SEND_IMAGE_ALLOWED_EXTS: frozenset[str] = frozenset({
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp",
})

# Feishu IM image cap is 10 MiB. Beyond that the upload silently 400s.
# 飞书图片消息上限 10 MiB.
_SEND_IMAGE_MAX = 10 * 1024 * 1024


def _validate_send_image_path(path_str: str) -> tuple[Path | None, str | None]:
    """Validate a path for feishu_send_image / 图片路径校验.

    Returns (Path, None) on success, (None, error_message) on failure.
    校验:绝对路径 → 是文件 → 后缀 ∈ 图片白名单 → 非空 → ≤10MiB.
    """
    if not path_str:
        return None, "path is empty"
    p = Path(path_str)
    if not p.is_absolute():
        return None, f"path must be absolute: {path_str}"
    if not p.is_file():
        return None, f"not a regular file: {path_str}"
    ext = p.suffix.lower()
    if ext not in SEND_IMAGE_ALLOWED_EXTS:
        return None, f"extension {ext!r} is not on the image allowlist"
    size = p.stat().st_size
    if size <= 0:
        return None, f"file is empty: {path_str}"
    if size > _SEND_IMAGE_MAX:
        mb = size / (1024 * 1024)
        return None, f"image is {mb:.1f} MiB, over the 10MB feishu cap"
    return p, None


async def handle_send_image(client, chat_id: str, args: dict) -> str:
    """Validate args and forward to feishu_sdk.send_image_msg / 校验后转发 SDK.

    args:
      path: absolute path to a .png/.jpg/.jpeg/.gif/.webp/.bmp file
    Returns "ok" on success, "ERROR: ..." on validation or SDK failure.
    """
    path_str = (args or {}).get("path", "")
    p, err = _validate_send_image_path(path_str)
    if err is not None or p is None:
        return f"ERROR: {err}"
    try:
        ok = await asyncio.to_thread(
            feishu_sdk.send_image_msg, client, chat_id, str(p),
        )
    except Exception as exc:
        return f"ERROR: feishu SDK raised: {exc}"
    if not ok:
        return "ERROR: feishu API rejected the upload"
    return "ok"


async def handle_list_inbox(client, chat_id: str, args: dict) -> str:
    """Will: list recent files in inbox_store INBOX_ROOT / 任务 9."""
    raise NotImplementedError("feishu_list_inbox: implemented in task 9")


# Tool registry — Tasks 8 and 9 will append their entries below.
# 工具注册表,任务 8/9 继续追加.
TOOL_DEFS: list[Tool] = [
    Tool(
        name="feishu_send_file",
        description=(
            "Send a local file to the current Feishu chat. The path must be "
            "absolute, the extension must be on the allowlist (and not on the "
            "deny-list), the file must be non-empty and ≤30 MiB. An optional "
            "caption is shown in the file message. "
            "向当前飞书会话发送本地文件,需绝对路径、白名单后缀、非空且不超过 30MiB."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute path of the file to send.",
                },
                "caption": {
                    "type": "string",
                    "description": "Optional caption shown alongside the file.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    ),
    Tool(
        name="feishu_send_image",
        description=(
            "Send a local image (png/jpg/jpeg/gif/webp/bmp, ≤10 MiB) to the "
            "current Feishu chat. Path must be absolute and the file non-empty. "
            "向当前飞书会话发送本地图片,需绝对路径、白名单后缀、非空且不超过 10MiB."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Absolute path of the image to send.",
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    ),
]
