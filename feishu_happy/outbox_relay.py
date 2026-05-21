"""Detect images Claude Code emitted into thread.cwd and prep them for re-upload.

设计文档 §4.2.4 方案 A:session 结束时扫 cwd,把 since_ts 之后新出现的
*.png / *.jpg / *.jpeg / *.svg / *.gif 收回来,按 mtime 升序送
feishu_sdk.send_image_file。
"""
from __future__ import annotations

import logging
from pathlib import Path

from PIL import Image, UnidentifiedImageError

log = logging.getLogger("feishu_happy.outbox")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".svg", ".gif"}
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB,Claude 单图上限上下浮动
# Walk depth cap to avoid pathological deep trees / 防深目录递归爆炸
_MAX_DEPTH = 4


def _verify_image(p: Path) -> bool:
    """Pillow.verify guards against corrupt files; svg goes by-bytes only.

    SVG 是文本,Pillow 解不了,只校验非空."""
    if p.suffix.lower() == ".svg":
        return p.stat().st_size > 0
    try:
        with Image.open(p) as im:
            im.verify()
        return True
    except (UnidentifiedImageError, OSError, SyntaxError) as exc:
        log.info("scan_new_images: drop corrupt %s: %s", p, exc)
        return False


def _walk(root: Path, depth: int = 0):
    """Yield files under root, capped at _MAX_DEPTH levels."""
    if depth > _MAX_DEPTH:
        return
    try:
        for entry in root.iterdir():
            if entry.is_dir():
                yield from _walk(entry, depth + 1)
            elif entry.is_file():
                yield entry
    except (PermissionError, FileNotFoundError):
        return


def scan_new_images(
    cwd: str,
    since_ts: float,
    max_n: int = 5,
    exclude_exts: list[str] | None = None,
) -> list[Path]:
    """Return image files in cwd modified after since_ts, oldest first.

    参数:
        cwd:          起始目录 (thread.cwd).
        since_ts:     仅看 mtime > since_ts 的文件.
        max_n:        上限,按 mtime 升序截断.
        exclude_exts: 按扩展名 (小写,带 dot) 排除.
    """
    excludes = {(e or "").lower() for e in (exclude_exts or [])}
    root = Path(cwd)
    if not root.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    for f in _walk(root):
        ext = f.suffix.lower()
        if ext not in IMAGE_EXTS:
            continue
        if ext in excludes:
            continue
        try:
            st = f.stat()
        except OSError:
            continue
        if st.st_mtime <= since_ts:
            continue
        if st.st_size > MAX_IMAGE_BYTES:
            log.info("scan_new_images: skip oversize %s (%d bytes)", f, st.st_size)
            continue
        if not _verify_image(f):
            continue
        candidates.append((st.st_mtime, f))
    candidates.sort(key=lambda kv: kv[0])
    return [p for _, p in candidates[:max_n]]
