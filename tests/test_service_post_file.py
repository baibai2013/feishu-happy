"""service.py msg_type='post' with file elements / post 富文本含 file 测试.

Verify post-type messages with file elements:
- multiple file tags lands all + dispatch with file_paths / 多 file 元素全部落盘并调度
- text-only post unchanged (file_paths empty) / 纯文字 post 不动
- file-only post (no text) still dispatches with prompt_extra / 只 file 也能调度
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from feishu_happy import service


def _make_data(content: str, message_id: str = "om_post_1",
               chat_id: str = "oc_chat_X", sender: str = "ou_u_1",
               chat_type: str = "p2p") -> SimpleNamespace:
    """Build minimal post-message data fixture / 构造最小 post 消息."""
    msg = SimpleNamespace(
        message_id=message_id,
        message_type="post",
        chat_type=chat_type,
        chat_id=chat_id,
        content=content,
        mentions=[],
        parent_id="",
    )
    sender_ns = SimpleNamespace(sender_id=SimpleNamespace(open_id=sender))
    return SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender_ns))


@pytest.fixture(autouse=True)
def _reset_service(monkeypatch):
    """Each test starts clean / 每个测试干净起步."""
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())


def _capture_dispatch(monkeypatch):
    """Patch run_coroutine_threadsafe to capture handle_message kwargs.

    桩 run_coroutine_threadsafe,把 coroutine 的 frame.f_locals 拍下来再 close."""
    captured: dict = {}

    def fake(coro, _loop):
        if hasattr(coro, "cr_frame") and coro.cr_frame is not None:
            captured["args"] = coro.cr_frame.f_locals.copy()
        coro.close()
        return MagicMock()

    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe", fake)
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())
    return captured


def test_post_with_two_files(monkeypatch, tmp_path):
    """post with text + 2 file elements lands both / post + 2 file 全部落盘."""
    p1 = tmp_path / "a.py"; p1.write_text("a=1\n")
    p2 = tmp_path / "b.csv"; p2.write_text("x,y\n")

    calls: list[dict] = []

    def fake_ingest(_client, _mid, _cid, meta):
        calls.append(meta)
        if meta["file_name"] == "a.py":
            return p1, "【附带文件】a.py"
        if meta["file_name"] == "b.csv":
            return p2, "【附带文件】b.csv"
        return None, ""

    monkeypatch.setattr(service.inbox_store, "ingest_file", fake_ingest)

    captured = _capture_dispatch(monkeypatch)

    content = json.dumps({"content": [[
        {"tag": "text", "text": "看一下 "},
        {"tag": "file", "file_key": "k1", "file_name": "a.py", "file_size": 4},
        {"tag": "file", "file_key": "k2", "file_name": "b.csv", "file_size": 4},
    ]]})
    service._on_message_inner(_make_data(content, message_id="om_post_2files"))

    assert len(calls) == 2
    assert "args" in captured
    assert captured["args"].get("file_paths") == [p1, p2]
    text_dispatched = captured["args"].get("text", "")
    assert "看一下" in text_dispatched
    assert text_dispatched.count("【附带文件】") == 2


def test_post_text_only_unchanged(monkeypatch):
    """Pure-text post: file_paths empty, ingest never called / 纯文字 post 不调 ingest."""
    monkeypatch.setattr(service.inbox_store, "ingest_file",
                        lambda *a, **kw: pytest.fail("ingest should not be called"))
    captured = _capture_dispatch(monkeypatch)

    content = json.dumps({"content": [[{"tag": "text", "text": "你好"}]]})
    service._on_message_inner(_make_data(content, message_id="om_post_text"))

    assert "args" in captured
    assert captured["args"].get("file_paths") == []
    assert "你好" in captured["args"].get("text", "")


def test_post_file_only_no_text(monkeypatch, tmp_path):
    """Post with only file element: dispatched, text == prompt_extra / 仅 file 也调度."""
    p = tmp_path / "log.txt"; p.write_text("ok")

    monkeypatch.setattr(
        service.inbox_store, "ingest_file",
        lambda c, mid, cid, meta: (p, f"【附带文件】{meta['file_name']}"),
    )
    captured = _capture_dispatch(monkeypatch)

    content = json.dumps({"content": [[
        {"tag": "file", "file_key": "k", "file_name": "log.txt", "file_size": 2},
    ]]})
    service._on_message_inner(_make_data(content, message_id="om_post_filo"))

    assert "args" in captured
    assert captured["args"].get("file_paths") == [p]
    assert captured["args"].get("text", "").startswith("【附带文件】log.txt")
