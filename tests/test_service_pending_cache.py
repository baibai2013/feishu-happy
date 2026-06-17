"""_pending_images list + TTL + LRU / 待图缓存升级 测试."""
# Verify pending image cache supports list, TTL, and LRU eviction
# 验证待图缓存支持 list、TTL 过期、LRU 淘汰
import pytest
from feishu_happy import service


@pytest.fixture(autouse=True)
def _reset_state():
    """Each test starts with a clean cache / 每个测试都从干净缓存起."""
    service._pending_images.clear()
    service._pending_images_at.clear()
    yield
    service._pending_images.clear()
    service._pending_images_at.clear()


def test_append_keeps_list(red_png, blue_png):
    """Multiple puts on same key form a list / 同 key 多次 put 变成列表."""
    key = ("c1", "u1")
    service._pending_put(key, red_png)
    service._pending_put(key, blue_png)
    assert service._pending_images[key] == [red_png, blue_png]


def test_ttl_expires(monkeypatch, red_png):
    """After TTL, cleanup drops the entry / 超过 TTL 后清理掉."""
    key = ("c1", "u1")
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    service._pending_put(key, red_png)
    monkeypatch.setattr(service.time, "time", lambda: 1000.0 + service._PENDING_TTL + 1)
    service._cleanup_pending()
    assert key not in service._pending_images
    assert key not in service._pending_images_at


def test_lru_eviction(monkeypatch, red_png):
    """Over cap evicts oldest / 超过上限淘汰最旧."""
    monkeypatch.setattr(service, "_PENDING_MAX", 3)
    for i in range(4):
        monkeypatch.setattr(service.time, "time", lambda i=i: 2000.0 + i)
        service._pending_put((f"c{i}", "u"), red_png)
    service._cleanup_pending()
    assert ("c0", "u") not in service._pending_images
    assert len(service._pending_images) == 3
