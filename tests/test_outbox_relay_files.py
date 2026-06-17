"""outbox_relay.scan_new_files / 扫描 cwd 找新文件测试.

Verify the non-image companion to scan_new_images:
- ext-based filtering: skip image exts + caller-extra excludes / 排除图扩展+用户自定义
- mtime > since_ts only / 只看新文件
- skip .git / __pycache__ / node_modules / .venv / .pytest_cache dirs / 跳脏目录
- 30MB size cap / 30MB 上限
- max_results safety valve / 上限保护
- mtime-asc sort / 按 mtime 升序返回
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace

from feishu_happy import outbox_relay


def _touch(p: Path, mtime: float, content: bytes = b"x") -> Path:
    """Create file with given mtime / 造一个指定 mtime 的文件."""
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    os.utime(p, (mtime, mtime))
    return p


def test_scan_new_files_basic(tmp_path):
    """5 files including .png/.jpg/.md/.pdf/.log → only .md + .pdf returned.

    5 个文件混合,只返回 .md + .pdf(按 mtime 升序)."""
    now = time.time()
    _touch(tmp_path / "a.png", now + 1)
    _touch(tmp_path / "b.jpg", now + 2)
    md = _touch(tmp_path / "c.md", now + 3)
    pdf = _touch(tmp_path / "d.pdf", now + 4)
    _touch(tmp_path / "e.log", now + 5)  # in DEFAULT_EXCLUDE_EXTS_EXTRA

    out = outbox_relay.scan_new_files(tmp_path, since_ts=now)
    assert [p.name for p in out] == ["c.md", "d.pdf"]
    assert out[0] == md.resolve()
    assert out[1] == pdf.resolve()


def test_scan_new_files_old_files_excluded(tmp_path):
    """Files older than since_ts → not returned / mtime 早于 since_ts 不返回."""
    now = time.time()
    _touch(tmp_path / "old.md", now - 100)
    new = _touch(tmp_path / "new.md", now + 1)
    out = outbox_relay.scan_new_files(tmp_path, since_ts=now)
    assert [p.name for p in out] == ["new.md"]
    assert out[0] == new.resolve()


def test_scan_new_files_skip_git_dir(tmp_path):
    """Files under .git/objects/ → not returned / .git 下的文件被跳过."""
    now = time.time()
    _touch(tmp_path / ".git" / "objects" / "abc.bin", now + 1)
    _touch(tmp_path / "__pycache__" / "x.pyc.bak", now + 1)  # bak ext, not pyc — but in skipped dir
    _touch(tmp_path / "node_modules" / "lib.md", now + 1)
    keep = _touch(tmp_path / "ok.md", now + 1)

    out = outbox_relay.scan_new_files(tmp_path, since_ts=now)
    assert [p.name for p in out] == ["ok.md"]
    assert out[0] == keep.resolve()


def test_scan_new_files_size_cap(tmp_path, monkeypatch):
    """40MB file → skipped, 1KB sibling kept / 40MB 跳过,小文件保留."""
    now = time.time()
    big = _touch(tmp_path / "huge.pdf", now + 1)
    small = _touch(tmp_path / "tiny.md", now + 1)

    real_stat = Path.stat

    def fake_stat(self, *a, **kw):
        if self == big:
            return SimpleNamespace(st_size=40 * 1024 * 1024,
                                   st_mtime=now + 1, st_mode=0o100644)
        return real_stat(self, *a, **kw)
    monkeypatch.setattr(Path, "stat", fake_stat)

    out = outbox_relay.scan_new_files(tmp_path, since_ts=now)
    assert [p.name for p in out] == ["tiny.md"]
    assert out[0] == small.resolve()


def test_scan_new_files_extra_exclude(tmp_path):
    """Caller-supplied .tmp ext → tmp file dropped / 调用方追加 .tmp 排除生效."""
    now = time.time()
    _touch(tmp_path / "draft.tmp", now + 1)
    keep = _touch(tmp_path / "report.md", now + 1)

    excludes = (outbox_relay.DEFAULT_IMAGE_EXTS
                | outbox_relay.DEFAULT_EXCLUDE_EXTS_EXTRA
                | {".tmp"})
    out = outbox_relay.scan_new_files(tmp_path, since_ts=now, exclude_exts=excludes)
    assert [p.name for p in out] == ["report.md"]
    assert out[0] == keep.resolve()


def test_scan_new_files_max_results(tmp_path):
    """50 new files → returned list capped at max_results / 50 个文件,被截到上限."""
    now = time.time()
    for i in range(50):
        _touch(tmp_path / f"f{i:02d}.md", now + i + 1)
    out = outbox_relay.scan_new_files(tmp_path, since_ts=now, max_results=10)
    assert len(out) == 10
    # mtime ascending: oldest 10 first / 按 mtime 升序,前 10 是最旧的 10 个
    assert {p.name for p in out} == {f"f{i:02d}.md" for i in range(10)}
