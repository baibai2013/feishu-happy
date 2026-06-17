"""inbox_store gc_once / gc_loop 双策略 GC 测试.

Verify two-phase GC at the mid-directory level:
- phase 1: dirs with mtime older than GC_MAX_AGE_DAYS removed / 龄期超限删除
- phase 2: total bytes over GC_MAX_TOTAL_BYTES → oldest first until under cap / LRU 限额
- robustness: missing dirs mid-flight don't raise / 中途丢盘不抛异常
- gc_loop: loops gc_once() with sleep, exits on cancellation / 循环 + cancel 退出
"""
import asyncio
import os
import time
from pathlib import Path

import pytest

from feishu_happy import inbox_store


def _make_mid_dir(root: Path, chat: str, mid: str, *, mtime: float, size: int) -> Path:
    """Build root/<chat>/<mid>/data.bin with given size + mtime / 构造一个指定大小和 mtime 的 mid 目录."""
    d = root / chat / mid
    d.mkdir(parents=True, exist_ok=True)
    f = d / "data.bin"
    f.write_bytes(b"x" * size)
    os.utime(d, (mtime, mtime))
    os.utime(f, (mtime, mtime))
    return d


# ── gc_once: age phase ────────────────────────────────────────────────────────

def test_gc_removes_aged_dir(monkeypatch, tmp_path):
    """8-day-old dir gets purged, fresh dir survives / 8 天前的目录被删,新目录留."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)
    monkeypatch.setattr(inbox_store, "GC_MAX_AGE_DAYS", 7)
    monkeypatch.setattr(inbox_store, "GC_MAX_TOTAL_BYTES", 1 << 40)  # huge → no LRU pressure / 关 LRU

    now = time.time()
    old = _make_mid_dir(tmp_path, "c1", "m_old", mtime=now - 8 * 86400, size=10)
    new = _make_mid_dir(tmp_path, "c1", "m_new", mtime=now, size=10)

    report = inbox_store.gc_once(now=now)

    assert not old.exists()
    assert new.exists()
    assert any("m_old" in str(p) for p in report["aged_removed"])
    assert report["lru_removed"] == []


# ── gc_once: LRU phase ────────────────────────────────────────────────────────

def test_gc_lru_when_over_limit(monkeypatch, tmp_path):
    """3 dirs × 80B each = 240B > cap 100B → drop oldest until under cap.

    总量 240 > 100,按 mtime 升序删 m1,再删 m2,m3 留。"""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)
    monkeypatch.setattr(inbox_store, "GC_MAX_AGE_DAYS", 99999)  # disable age phase / 关龄期
    monkeypatch.setattr(inbox_store, "GC_MAX_TOTAL_BYTES", 100)

    now = time.time()
    m1 = _make_mid_dir(tmp_path, "c", "m1", mtime=now - 300, size=80)
    m2 = _make_mid_dir(tmp_path, "c", "m2", mtime=now - 200, size=80)
    m3 = _make_mid_dir(tmp_path, "c", "m3", mtime=now - 100, size=80)

    report = inbox_store.gc_once(now=now)

    assert not m1.exists()
    assert not m2.exists()
    assert m3.exists()
    assert {Path(p).name for p in report["lru_removed"]} == {"m1", "m2"}


# ── gc_once robustness ────────────────────────────────────────────────────────

def test_gc_handles_missing_dir(monkeypatch, tmp_path):
    """Pre-deleted dir between scan and rmtree → no exception / 中途消失不抛."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)
    monkeypatch.setattr(inbox_store, "GC_MAX_AGE_DAYS", 1)
    monkeypatch.setattr(inbox_store, "GC_MAX_TOTAL_BYTES", 1 << 40)

    now = time.time()
    d1 = _make_mid_dir(tmp_path, "c", "ghost", mtime=now - 2 * 86400, size=10)
    d2 = _make_mid_dir(tmp_path, "c", "alive", mtime=now - 2 * 86400, size=10)

    # Hijack rmtree: delete d1 *before* gc_once tries to / 在 gc 调用前先把 d1 删了
    import shutil
    real = shutil.rmtree

    def flaky(p, *a, **kw):
        if Path(p).name == "ghost":
            real(p, *a, **kw)  # first call OK / 第一次成功
            real(p, *a, **kw)  # second call: already gone → would FileNotFoundError
            return
        real(p, *a, **kw)

    monkeypatch.setattr(inbox_store.shutil, "rmtree", flaky)

    # Should not raise / 不应抛
    inbox_store.gc_once(now=now)
    assert not d1.exists()


# ── gc_loop ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_gc_loop_calls_gc_once_periodically(monkeypatch, tmp_path):
    """Loop invokes gc_once at least once before cancellation / 取消前至少调一次 gc_once."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    calls: list[int] = []
    monkeypatch.setattr(inbox_store, "gc_once", lambda now=None: calls.append(1) or {"aged_removed": [], "lru_removed": []})

    task = asyncio.create_task(inbox_store.gc_loop(interval_seconds=0.01))
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert len(calls) >= 1
