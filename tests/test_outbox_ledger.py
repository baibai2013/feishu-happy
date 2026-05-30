"""跨进程「已发送」账本回归。

线上 bug：模型用 MCP feishu_send_image 主动发图后，handler 的 auto-outbox 又扫到
同一文件再发一次 → 图片发两次。修复：MCP 发送成功登记到账本，outbox 扫描时排除。
锁定：record_sent / recently_sent 的 chat 作用域、since_ts 窗口、TTL 过期。
"""
import json
import time

import pytest

from feishu_happy import outbox_relay


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    p = tmp_path / "outbox_sent.jsonl"
    monkeypatch.setenv("FEISHU_HAPPY_OUTBOX_LEDGER", str(p))
    return p


def test_record_then_recently_sent_roundtrip(ledger, tmp_path):
    img = tmp_path / "a.png"
    img.write_bytes(b"x")
    since = time.time()
    outbox_relay.record_sent("chatA", img)
    sent = outbox_relay.recently_sent("chatA", since)
    assert str(img.resolve()) in sent


def test_recently_sent_scoped_by_chat(ledger, tmp_path):
    img = tmp_path / "b.png"
    img.write_bytes(b"x")
    since = time.time()
    outbox_relay.record_sent("chatA", img)
    # 另一个 chat 不应看到 chatA 发过的
    assert outbox_relay.recently_sent("chatB", since) == set()


def test_recently_sent_respects_since_window(ledger, tmp_path):
    img = tmp_path / "c.png"
    img.write_bytes(b"x")
    outbox_relay.record_sent("chatA", img)
    # since_ts 在未来 → 本条记录(过去发的)不该被包含
    future = time.time() + 100
    assert outbox_relay.recently_sent("chatA", future) == set()


def test_recently_sent_drops_expired(ledger, tmp_path):
    # 手写一条超过 TTL 的旧记录
    old = {"chat": "chatA", "path": str((tmp_path / "old.png").resolve()),
           "ts": time.time() - outbox_relay._LEDGER_TTL - 10}
    ledger.write_text(json.dumps(old) + "\n", encoding="utf-8")
    assert outbox_relay.recently_sent("chatA", 0) == set()


def test_record_sent_swallows_errors(monkeypatch):
    # 路径无法 resolve / 账本不可写时也绝不抛(发送主流程不受影响)
    monkeypatch.setenv("FEISHU_HAPPY_OUTBOX_LEDGER", "/proc/nonexistent/x.jsonl")
    outbox_relay.record_sent("chatA", "relative/maybe.png")  # 不抛即通过
