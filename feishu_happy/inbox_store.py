"""Feishu file inbox: download → land → optional inline → GC.

设计文档 §5.1-5.3:
- ingest_file:  下载文件资源 → 落盘到 <root>/<chat_short>/<mid_short>/<name> → 拼 prompt 片段
- gc_loop:      后台异步循环,7 天龄期 + 1 GB LRU 双策略
- configure:    service.start() 注入 cfg.inbox 的值,覆盖 module 默认.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from feishu_happy.feishu_sdk import download_file_resource

log = logging.getLogger("feishu_happy.inbox")

# ── module-level 配置(configure() 可覆盖)────────────────────────────────────
INBOX_ROOT: Path = Path.home() / ".feishu-happy" / "inbox"
INLINE_LIMIT_BYTES: int = 8 * 1024
GC_MAX_AGE_DAYS: int = 7
GC_MAX_TOTAL_BYTES: int = 1 * 1024 * 1024 * 1024

# Text-like extensions eligible for inline preview / 可 inline 的文本扩展白名单
TEXT_EXTS = {
    ".txt", ".md", ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs",
    ".java", ".kt", ".c", ".cpp", ".h", ".hpp",
    ".sh", ".bash", ".sql", ".html", ".css", ".xml", ".csv",
    ".json", ".yaml", ".yml", ".toml", ".ini", ".conf", ".log",
    ".env.example",
}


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
    if save_path.exists():
        # Idempotent: same chat+mid+name already landed → skip network round-trip.
        # 幂等:相同 chat+mid+name 已落盘,跳过重复下载.
        ok = True
    else:
        ok = download_file_resource(client, message_id, file_key, save_path)
    if not ok:
        return None, ""

    snippet = (
        f"【附带文件】{file_name} (大小 {file_size} bytes)\n"
        f"绝对路径: {save_path}\n"
        f"如需查看完整内容,请用 Read 工具读这个绝对路径。"
    )

    # Optional inline preview for small text files / 小文本文件 inline 预览
    try:
        if save_path.suffix.lower() in TEXT_EXTS:
            disk_size = save_path.stat().st_size
            if 0 < disk_size <= INLINE_LIMIT_BYTES * 4:
                txt = save_path.read_text(encoding="utf-8", errors="replace")
                if len(txt.encode("utf-8")) > INLINE_LIMIT_BYTES:
                    txt = txt[: INLINE_LIMIT_BYTES // 2] + "\n…(截断,完整请用 Read 工具读)"
                snippet += f"\n\n【文件内容】\n```\n{txt}\n```\n"
    except Exception as exc:
        log.warning("inline preview skipped for %s: %s", save_path, exc)

    return save_path, snippet


# ── GC ────────────────────────────────────────────────────────────────────────

def _list_mid_dirs(root: Path) -> list[Path]:
    """Return all <root>/<chat>/<mid> dirs (two levels deep) / 扫两层得到所有 mid 目录."""
    if not root.exists():
        return []
    out: list[Path] = []
    for chat_dir in root.iterdir():
        if not chat_dir.is_dir():
            continue
        for mid_dir in chat_dir.iterdir():
            if mid_dir.is_dir():
                out.append(mid_dir)
    return out


def _dir_size(p: Path) -> int:
    """Sum bytes under p / 累加目录字节."""
    total = 0
    try:
        for f in p.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total


def gc_once(now: float | None = None) -> dict:
    """Run one age + LRU GC pass over INBOX_ROOT.

    Phase 1 删除 mtime 早于 GC_MAX_AGE_DAYS 的 mid 目录;
    Phase 2 若总大小 > GC_MAX_TOTAL_BYTES,按 mtime 升序删到达标。
    """
    now = now if now is not None else time.time()
    aged_removed: list[str] = []
    lru_removed: list[str] = []

    age_cutoff = now - GC_MAX_AGE_DAYS * 86400

    # Phase 1: age / 龄期删除
    for d in _list_mid_dirs(INBOX_ROOT):
        try:
            mtime = d.stat().st_mtime
        except OSError:
            log.warning("gc: stat failed for %s, skipped", d)
            continue
        if mtime < age_cutoff:
            try:
                shutil.rmtree(d)
                aged_removed.append(str(d))
            except FileNotFoundError:
                aged_removed.append(str(d))
            except OSError as exc:
                log.warning("gc: rmtree %s failed: %s", d, exc)

    # Phase 2: LRU size cap / LRU 限额
    survivors: list[tuple[Path, float, int]] = []
    for d in _list_mid_dirs(INBOX_ROOT):
        try:
            mtime = d.stat().st_mtime
        except OSError:
            continue
        survivors.append((d, mtime, _dir_size(d)))

    total = sum(sz for _, _, sz in survivors)
    if total > GC_MAX_TOTAL_BYTES:
        survivors.sort(key=lambda t: t[1])  # oldest first / 最旧先删
        for d, _, sz in survivors:
            if total <= GC_MAX_TOTAL_BYTES:
                break
            try:
                shutil.rmtree(d)
                lru_removed.append(str(d))
                total -= sz
            except FileNotFoundError:
                lru_removed.append(str(d))
                total -= sz
            except OSError as exc:
                log.warning("gc: lru rmtree %s failed: %s", d, exc)

    return {"aged_removed": aged_removed, "lru_removed": lru_removed}


async def gc_loop(interval_seconds: int = 86400) -> None:
    """Background GC loop / 后台 GC 死循环."""
    while True:
        try:
            gc_once()
        except Exception:
            log.exception("inbox gc_once error")
        await asyncio.sleep(interval_seconds)
