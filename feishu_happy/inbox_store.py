"""Feishu file inbox: download → land → optional inline → GC.

设计文档 §5.1-5.3:
- ingest_file:  下载文件资源 → 落盘到 <root>/<chat_short>/<mid_short>/<name> → 拼 prompt 片段
- gc_loop:      后台异步循环,7 天龄期 + 1 GB LRU 双策略
- configure:    service.start() 注入 cfg.inbox 的值,覆盖 module 默认.
"""
from __future__ import annotations

import logging
from pathlib import Path

from feishu_happy.feishu_sdk import download_file_resource

log = logging.getLogger("feishu_happy.inbox")

# ── module-level 配置(configure() 可覆盖)────────────────────────────────────
INBOX_ROOT: Path = Path.home() / ".feishu-happy" / "inbox"
INLINE_LIMIT_BYTES: int = 8 * 1024
GC_MAX_AGE_DAYS: int = 7
GC_MAX_TOTAL_BYTES: int = 1 * 1024 * 1024 * 1024


def configure(*, root: Path, inline_text_limit_kb: int,
              gc_max_age_days: int, gc_max_total_gb: int) -> None:
    """Inject runtime config into module globals / 由 service.start() 把 cfg.inbox 注入."""
    global INBOX_ROOT, INLINE_LIMIT_BYTES, GC_MAX_AGE_DAYS, GC_MAX_TOTAL_BYTES
    INBOX_ROOT = Path(root)
    INLINE_LIMIT_BYTES = int(inline_text_limit_kb) * 1024
    GC_MAX_AGE_DAYS = int(gc_max_age_days)
    GC_MAX_TOTAL_BYTES = int(gc_max_total_gb) * 1024 * 1024 * 1024


def _short(s: str) -> str:
    """Last-8 of an id, '' if missing / 取末 8 位作为目录段."""
    return (s or "")[-8:]


def ingest_file(client, message_id: str, chat_id: str,
                file_meta: dict) -> tuple[Path | None, str]:
    """Download file resource, land it, return (path, prompt_snippet).

    file_meta 是飞书消息 content 解析出的 dict, 至少含 file_key/file_name/file_size.
    成功 → (绝对路径, 含路径与提示的 prompt 片段);失败 → (None, "").
    """
    file_key = file_meta.get("file_key", "")
    file_name = file_meta.get("file_name", "") or "unnamed"
    file_size = int(file_meta.get("file_size") or 0)
    if not file_key:
        return None, ""

    save_path = INBOX_ROOT / _short(chat_id) / _short(message_id) / file_name
    ok = download_file_resource(client, message_id, file_key, save_path)
    if not ok:
        return None, ""

    snippet = (
        f"【附带文件】{file_name} (大小 {file_size} bytes)\n"
        f"绝对路径: {save_path}\n"
        f"如需查看完整内容,请用 Read 工具读这个绝对路径。"
    )
    return save_path, snippet
