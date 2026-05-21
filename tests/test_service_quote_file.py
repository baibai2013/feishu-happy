"""quote/parent-message file ingest / 引用消息含 file 的处理测试.

Verify _on_message_inner picks up file elements from parent_id messages:
- parent file-message → file_paths populated + dispatched / 父文件消息落盘并调度
- parent post with file element → file_paths populated / 父 post 含 file 落盘
- parent text only → file_paths == [] / 父纯文本不动
- main text starts with "/" → skip parent file fetch / 命令跳过父文件抓取

Also covers `_fetch_parent_files` SDK branches:file / post / text / error.
同时直击 _fetch_parent_files 的四个分支:file / post / text / 错误.
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from feishu_happy import service


def _make_data(message_type: str, content: str, message_id: str = "om_msg_X",
               chat_id: str = "oc_chat_Q", sender: str = "ou_u_1",
               chat_type: str = "p2p", parent_id: str = "om_parent_X") -> SimpleNamespace:
    """Build a P2ImMessageReceiveV1-like duck w/ parent_id / 构造带 parent_id 的最小消息."""
    msg = SimpleNamespace(
        message_id=message_id,
        message_type=message_type,
        chat_type=chat_type,
        chat_id=chat_id,
        content=content,
        mentions=[],
        parent_id=parent_id,
    )
    sender_ns = SimpleNamespace(sender_id=SimpleNamespace(open_id=sender))
    return SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender_ns))


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    """Each test starts clean — empty dedup, mock client, neutral parent payload.

    每个测试干净起步:清去重、mock client、把父消息文本/图当作空."""
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())
    # default: parent text/imgs neutral so focus stays on the file branch
    # 默认父文本/父图都为空,焦点放到 file 通路
    monkeypatch.setattr(service, "_fetch_parent_payload", lambda _pid: ("", []))


def _capture_dispatch(monkeypatch):
    """Stub run_coroutine_threadsafe and capture handle_message kwargs.

    桩掉 run_coroutine_threadsafe,把协程入参拍下来再 close 避免 'never awaited' 警告."""
    captured: dict = {}

    def fake(coro, _loop):
        if hasattr(coro, "cr_frame") and coro.cr_frame is not None:
            captured["args"] = coro.cr_frame.f_locals.copy()
        coro.close()
        return MagicMock()

    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe", fake)
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())
    return captured


# ── 主流程: parent file 落盘并调度 ────────────────────────────────────────────

def test_quote_file_message_ingested(monkeypatch):
    """Reply to a parent file-message: file_paths populated / 回复父文件消息: file_paths 填充."""
    p = Path("/tmp/data.csv")

    monkeypatch.setattr(
        service, "_fetch_parent_files",
        lambda _pid: [{"file_key": "k", "file_name": "data.csv", "file_size": 1024}],
    )
    monkeypatch.setattr(
        service, "_ingest_metas",
        lambda _c, _mid, _cid, _metas: (
            "【附带文件】data.csv (1024 bytes)\n绝对路径: /tmp/data.csv",
            [p],
        ),
    )
    captured = _capture_dispatch(monkeypatch)

    content = json.dumps({"text": "看下这个"})
    service._on_message_inner(_make_data("text", content, message_id="om_main_1"))

    assert "args" in captured
    assert captured["args"].get("file_paths") == [p]
    text = captured["args"].get("text", "")
    assert "看下这个" in text
    assert "【附带文件】data.csv" in text


def test_quote_post_with_file(monkeypatch):
    """Parent is a post with a file element / 父 post 内含 file 元素."""
    p = Path("/tmp/spec.md")

    monkeypatch.setattr(
        service, "_fetch_parent_files",
        lambda _pid: [{"file_key": "k", "file_name": "spec.md", "file_size": 4096}],
    )
    monkeypatch.setattr(
        service, "_ingest_metas",
        lambda _c, _mid, _cid, _metas: ("【附带文件】spec.md", [p]),
    )
    captured = _capture_dispatch(monkeypatch)

    content = json.dumps({"text": "请总结"})
    service._on_message_inner(_make_data("text", content, message_id="om_main_2"))

    assert captured["args"].get("file_paths") == [p]
    assert "请总结" in captured["args"].get("text", "")
    assert "【附带文件】spec.md" in captured["args"].get("text", "")


def test_quote_text_only_unchanged(monkeypatch):
    """Parent is pure text, no files: file_paths stays empty / 父纯文本时 file_paths 仍为 []."""
    monkeypatch.setattr(service, "_fetch_parent_files", lambda _pid: [])

    # _ingest_metas should not be called when there are no file_metas
    # 没有 file_metas 时 _ingest_metas 不应被触发
    flag: dict = {"called": False}

    def boom(*_a, **_kw):
        flag["called"] = True
        return ("", [])

    monkeypatch.setattr(service, "_ingest_metas", boom)
    captured = _capture_dispatch(monkeypatch)

    content = json.dumps({"text": "hello"})
    service._on_message_inner(_make_data("text", content, message_id="om_main_3"))

    assert flag["called"] is False
    assert captured["args"].get("file_paths") == []


def test_command_skips_quote_file(monkeypatch):
    """Main text starts with '/': don't fetch parent files / 命令消息跳过 parent files."""
    flag: dict = {"called": False}

    def boom(_pid):
        flag["called"] = True
        return [{"file_key": "x", "file_name": "y", "file_size": 1}]

    monkeypatch.setattr(service, "_fetch_parent_files", boom)

    captured = _capture_dispatch(monkeypatch)
    content = json.dumps({"text": "/threads"})
    service._on_message_inner(_make_data("text", content, message_id="om_main_4"))

    assert flag["called"] is False
    # /threads command still dispatches handle_message but with empty file_paths
    # /threads 命令仍调度 handle_message,只是 file_paths 应为空
    assert "args" in captured
    assert captured["args"].get("file_paths") == []


# ── 直击 _fetch_parent_files 的 SDK 分支 ──────────────────────────────────────

def _fake_parent_resp(mtype: str, raw: dict):
    """Build a duck shaped like a successful SDK GetMessage response.

    构造一个像 SDK GetMessage 成功返回的 duck 对象."""
    m = SimpleNamespace(
        msg_type=mtype, message_type=mtype, message_id="pmid",
        body=SimpleNamespace(content=json.dumps(raw)),
    )
    return SimpleNamespace(success=lambda: True, code=0,
                           data=SimpleNamespace(items=[m]))


def test_fetch_parent_files_file_mtype():
    """mtype=file → single-element meta list / 父文件消息返回单元素 meta 列表."""
    service._client = MagicMock()
    service._client.im.v1.message.get.return_value = _fake_parent_resp(
        "file", {"file_key": "fk", "file_name": "a.py", "file_size": 12},
    )
    metas = service._fetch_parent_files("pmid")
    assert metas == [{"file_key": "fk", "file_name": "a.py", "file_size": 12}]


def test_fetch_parent_files_post_mtype_with_files():
    """mtype=post with 2 file elements → 2 metas in order / 父 post 多 file 按顺序返回."""
    service._client = MagicMock()
    service._client.im.v1.message.get.return_value = _fake_parent_resp("post", {
        "content": [
            [{"tag": "text", "text": "ctx "},
             {"tag": "file", "file_key": "k1", "file_name": "a.py", "file_size": 4}],
            [{"tag": "file", "file_key": "k2", "file_name": "b.csv", "file_size": 4}],
        ],
    })
    metas = service._fetch_parent_files("pmid")
    assert [m["file_name"] for m in metas] == ["a.py", "b.csv"]
    assert metas[0]["file_key"] == "k1"
    assert metas[1]["file_size"] == 4


def test_fetch_parent_files_text_returns_empty():
    """mtype=text → empty list / 父纯文本消息返回空."""
    service._client = MagicMock()
    service._client.im.v1.message.get.return_value = _fake_parent_resp(
        "text", {"text": "hello"},
    )
    assert service._fetch_parent_files("pmid") == []


def test_fetch_parent_files_sdk_failure_returns_empty():
    """SDK throws → empty list, never raises / SDK 抛异常时也返回空,不应再抛出."""
    service._client = MagicMock()
    service._client.im.v1.message.get.side_effect = RuntimeError("boom")
    assert service._fetch_parent_files("pmid") == []
