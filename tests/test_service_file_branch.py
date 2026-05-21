"""service.py msg_type='file' branch / service file 分支测试.

Verify that a file-type Feishu message:
- runs ingest_file -> dispatches handle_message with file_paths kwarg / 落盘后调度
- replies with red ❌ card on download fail and does NOT dispatch / 失败回卡不调度
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from feishu_happy import service


def _make_data(message_type: str, content: str, message_id: str = "om_msg_1",
               chat_id: str = "oc_chat_1", sender_open_id: str = "ou_user_1",
               chat_type: str = "p2p", parent_id: str = "") -> SimpleNamespace:
    """Build a minimal P2ImMessageReceiveV1-like duck for _on_message_inner.

    构造最小化的 data.event.message 与 sender 用于驱动入口函数."""
    msg = SimpleNamespace(
        message_id=message_id,
        message_type=message_type,
        chat_type=chat_type,
        chat_id=chat_id,
        content=content,
        mentions=[],
        parent_id=parent_id,
    )
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id=sender_open_id))
    event = SimpleNamespace(message=msg, sender=sender)
    return SimpleNamespace(event=event)


@pytest.fixture(autouse=True)
def _clean_dedup(monkeypatch):
    """Each test starts with empty dedup so message_id reuse works / 清去重."""
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())


def test_file_branch_calls_ingest_and_dispatches(monkeypatch, tmp_path):
    """msg_type='file' lands the file and dispatches handle_message / 文件分支调度."""
    landed = tmp_path / "a.py"
    landed.write_text("print('hi')\n")
    fake_snippet = "【附带文件】a.py (大小 12 bytes)\n绝对路径: " + str(landed)

    def fake_ingest(_client, _mid, _cid, _meta):
        return landed, fake_snippet

    monkeypatch.setattr(service.inbox_store, "ingest_file", fake_ingest)

    captured: dict = {}

    def fake_run_threadsafe(coro, _loop):
        # Drain coroutine args without awaiting / 不真跑协程,只看入参
        captured["args"] = coro.cr_frame.f_locals.copy() if hasattr(coro, "cr_frame") else {}
        coro.close()
        return MagicMock()

    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe", fake_run_threadsafe)
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())

    content = json.dumps({"file_key": "fk", "file_name": "a.py", "file_size": 12})
    data = _make_data("file", content, message_id="om_msg_F1")
    service._on_message_inner(data)

    assert "args" in captured, "handle_message coroutine was not scheduled"
    assert captured["args"].get("file_paths") == [landed]
    assert "【附带文件】" in captured["args"].get("text", "")


def test_file_branch_download_fail_replies_card(monkeypatch):
    """ingest returns (None, '') -> red card, no dispatch / 下载失败回红卡不调度."""
    monkeypatch.setattr(service.inbox_store, "ingest_file",
                        lambda *_a, **_kw: (None, ""))

    cards: list[tuple] = []
    monkeypatch.setattr(service, "reply_rich_card",
                        lambda *args, **_kw: cards.append(args))

    dispatched = []
    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe",
                        lambda *a, **kw: dispatched.append((a, kw)))

    content = json.dumps({"file_key": "fk", "file_name": "x.bin", "file_size": 1})
    data = _make_data("file", content, message_id="om_msg_F2")
    service._on_message_inner(data)

    assert len(cards) == 1
    # cards[0] = (client, message_id, title, body, color)
    assert "❌" in cards[0][2]
    assert cards[0][4] == "red"
    assert dispatched == []
