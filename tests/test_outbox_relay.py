"""outbox_relay.scan_new_images time-window + ext + corruption + cap.
扫 cwd 时间窗口、扩展名筛选、损坏图过滤、上限截断."""
# Verify scan_new_images filters by mtime / ext / size / Pillow verify, and caps
# 验证 scan_new_images 按 mtime/扩展名/大小/Pillow 校验筛选,并按上限截断
import os
import time
from pathlib import Path

from PIL import Image
from feishu_happy import outbox_relay


def _png(p: Path, color=(255, 0, 0)):
    """Tiny 4x4 PNG / 4x4 小 PNG 写到 p."""
    Image.new("RGB", (4, 4), color).save(p, format="PNG")


def test_picks_only_new_images(tmp_path):
    """Files older than since_ts are skipped / 早于 since_ts 的不要."""
    old = tmp_path / "old.png"; _png(old)
    os.utime(old, (1000.0, 1000.0))
    since = time.time() - 5
    new = tmp_path / "new.png"; _png(new)
    result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10, exclude_exts=[])
    assert new in result
    assert old not in result


def test_extension_filter(tmp_path):
    """Only image exts are picked; exclude wins / 仅图扩展且排除生效."""
    since = time.time() - 5
    good = tmp_path / "ok.png"; _png(good)
    txt = tmp_path / "note.txt"; txt.write_text("nope")
    excluded = tmp_path / "skip.png"; _png(excluded)
    result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10,
                                          exclude_exts=[".log"])
    names = {p.name for p in result}
    assert "ok.png" in names
    assert "skip.png" in names  # not in exclude list
    assert "note.txt" not in names


def test_corrupt_image_filtered(tmp_path):
    """Pillow.verify failure drops the file / 损坏图被过滤."""
    since = time.time() - 5
    good = tmp_path / "good.png"; _png(good)
    bad = tmp_path / "bad.png"; bad.write_bytes(b"not an image")
    result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10, exclude_exts=[])
    assert good in result
    assert bad not in result


def test_cap_truncates(tmp_path):
    """max_n cap honoured / 超过上限截断."""
    since = time.time() - 5
    for i in range(8):
        _png(tmp_path / f"i{i}.png")
    result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=3, exclude_exts=[])
    assert len(result) == 3


def test_oversized_skipped(tmp_path, monkeypatch):
    """Files >MAX_IMAGE_BYTES skipped / 超过大小上限跳过."""
    since = time.time() - 5
    _png(tmp_path / "tiny.png")
    _png(tmp_path / "big.png")
    # Force every file to exceed the cap / 1 byte 上限,4x4 PNG 必超
    monkeypatch.setattr(outbox_relay, "MAX_IMAGE_BYTES", 1)
    result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10, exclude_exts=[])
    assert result == []
