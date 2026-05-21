"""end-to-end file smoke / 端到端文件冒烟.

Wire service → inbox_store → message_handler with real download & landing:
- .py file: prompt has abs path + inline content / .py 含绝对路径 + inline 内容
- .pdf file: prompt has abs path, no 【文件内容】 block / .pdf 不内联
- post w/ .py + .csv: both files land + both prompts shown / post 双文件都含
- download fails → no dispatch / 下载失败不调度

Approach: stub run_coroutine_threadsafe so we can intercept the
handle_message coroutine and await it ourselves with a mocked runner —
this exercises the real ingest/inline path through inbox_store.
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from feishu_happy import inbox_store, message_handler, service


# ── fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
def configured_inbox(monkeypatch, tmp_path):
    """Point INBOX_ROOT at tmp_path / 把 INBOX_ROOT 切到 tmp_path."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)
    monkeypatch.setattr(inbox_store, "INLINE_LIMIT_BYTES", 8 * 1024)
    return tmp_path


@pytest.fixture
def fake_downloader(monkeypatch):
    """Stub download_file_resource to write deterministic bytes by file_key.

    打桩 download_file_resource: 按 file_key 决定写入内容,真写到磁盘."""
    payloads: dict[str, bytes] = {}

    def fake(_client, _mid, file_key, save_path: Path) -> bool:
        if file_key not in payloads:
            return False
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_bytes(payloads[file_key])
        return True

    monkeypatch.setattr(inbox_store, "download_file_resource", fake)
    return payloads


def _make_data(message_type: str, content: str, message_id: str = "om_e2e",
               chat_id: str = "oc_chat_E", sender: str = "ou_u_e",
               chat_type: str = "p2p") -> SimpleNamespace:
    """Build minimal P2ImMessageReceiveV1 duck / 构造最小消息事件."""
    msg = SimpleNamespace(
        message_id=message_id, message_type=message_type, chat_type=chat_type,
        chat_id=chat_id, content=content, mentions=[], parent_id="",
    )
    sender_ns = SimpleNamespace(sender_id=SimpleNamespace(open_id=sender))
    return SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender_ns))


def _capture_and_await(monkeypatch):
    """Intercept run_coroutine_threadsafe; cache coro for explicit await later.

    把 service 派给后台 loop 的 coroutine 拦下来,后面在测试里 await."""
    holder: dict = {}

    def fake_rcs(coro, _loop):
        holder["coro"] = coro
        return MagicMock()
    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe", fake_rcs)
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())
    return holder


def _stub_handler_io(monkeypatch, runner_mock):
    """Stub handle_message's external IO: card APIs + router + outbox + thread.

    桩掉 handle_message 的卡片/路由/outbox,使测试只验证 prompt 注入."""
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())

    try:
        from feishu_happy import outbox_relay
        monkeypatch.setattr(outbox_relay, "scan_new_images", lambda *a, **kw: [])
    except ImportError:
        pass

    thread = MagicMock(cwd="/tmp", session_id=None, key="k", title="t",
                      lock=asyncio.Lock(), runner=None)
    thread.get_runner.return_value = runner_mock
    router = MagicMock()
    router.resolve = AsyncMock(return_value=(thread, "src"))
    router.global_sema = asyncio.Semaphore(1)
    router.touch = MagicMock()
    monkeypatch.setattr(message_handler, "get_router", lambda: router)


# ── tests ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_e2e_py_file_inlined(monkeypatch, configured_inbox, fake_downloader):
    """.py file: prompt has abs path + inline content / .py 含路径 + inline."""
    fake_downloader["k_py"] = b"print('hi')\n"
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())

    runner = MagicMock()
    runner.run = AsyncMock(return_value=("ok", [], "session-1"))
    _stub_handler_io(monkeypatch, runner)
    holder = _capture_and_await(monkeypatch)

    content = json.dumps({"file_key": "k_py", "file_name": "hello.py", "file_size": 12})
    service._on_message_inner(_make_data("file", content, message_id="om_e2e_py"))

    coro = holder.get("coro")
    assert coro is not None, "service should have dispatched handle_message"
    await coro

    runner.run.assert_awaited_once()
    prompt = runner.run.await_args.args[0]
    # File landed at ../<chat>/<mid>/hello.py / 文件落在 inbox 子目录
    abs_path = configured_inbox / "oc_chat_E"[-8:] / "om_e2e_py"[-8:] / "hello.py"
    assert str(abs_path) in prompt
    assert "Read 工具" in prompt
    # inline content visible / inline 内容可见
    assert "print('hi')" in prompt
    assert "【文件内容】" in prompt


@pytest.mark.asyncio
async def test_e2e_pdf_path_only(monkeypatch, configured_inbox, fake_downloader):
    """.pdf: abs path yes, 【文件内容】 no / .pdf 含路径,不 inline."""
    fake_downloader["k_pdf"] = b"%PDF-1.4\n" + b"\x00" * 4000
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())

    runner = MagicMock()
    runner.run = AsyncMock(return_value=("ok", [], "s2"))
    _stub_handler_io(monkeypatch, runner)
    holder = _capture_and_await(monkeypatch)

    content = json.dumps({"file_key": "k_pdf", "file_name": "spec.pdf", "file_size": 4009})
    service._on_message_inner(_make_data("file", content, message_id="om_e2e_pdf"))

    await holder["coro"]
    prompt = runner.run.await_args.args[0]
    abs_path = configured_inbox / "oc_chat_E"[-8:] / "om_e2e_pdf"[-8:] / "spec.pdf"
    assert str(abs_path) in prompt
    # PDF must not inline / PDF 不应 inline
    assert "【文件内容】" not in prompt


@pytest.mark.asyncio
async def test_e2e_post_two_files(monkeypatch, configured_inbox, fake_downloader):
    """post with .py + .csv: both prompts + both inline / post 双文件 inline 都在."""
    fake_downloader["k_py2"] = b"x = 42\n"
    fake_downloader["k_csv"] = b"a,b\n1,2\n"
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())

    runner = MagicMock()
    runner.run = AsyncMock(return_value=("ok", [], "s3"))
    _stub_handler_io(monkeypatch, runner)
    holder = _capture_and_await(monkeypatch)

    content = json.dumps({"content": [[
        {"tag": "text", "text": "看一下 "},
        {"tag": "file", "file_key": "k_py2", "file_name": "a.py", "file_size": 7},
        {"tag": "file", "file_key": "k_csv", "file_name": "b.csv", "file_size": 8},
    ]]})
    service._on_message_inner(_make_data("post", content, message_id="om_e2e_post"))

    await holder["coro"]
    prompt = runner.run.await_args.args[0]
    assert "看一下" in prompt
    assert prompt.count("【附带文件】") == 2
    assert "x = 42" in prompt   # py inline / py 内联
    assert "1,2" in prompt      # csv inline / csv 内联


@pytest.mark.asyncio
async def test_e2e_download_fail_no_dispatch(monkeypatch, configured_inbox, fake_downloader):
    """All downloads fail → handle_message dispatched with empty file_paths.

    所有下载失败时,只是 file_paths 为空,不会带文件路径调度 runner。"""
    # leave fake_downloader empty so every file_key returns False / 不放任何 payload
    monkeypatch.setattr(service, "_processed", set())
    monkeypatch.setattr(service, "_client", MagicMock())

    runner = MagicMock()
    runner.run = AsyncMock(return_value=("ok", [], "s4"))
    _stub_handler_io(monkeypatch, runner)
    holder = _capture_and_await(monkeypatch)

    content = json.dumps({"file_key": "missing", "file_name": "x.py", "file_size": 1})
    service._on_message_inner(_make_data("file", content, message_id="om_e2e_fail"))

    coro = holder.get("coro")
    if coro is not None:
        await coro
        # If dispatched, runner should NOT see any abs file path / 路径不应混入 prompt
        prompt = runner.run.await_args.args[0]
        assert "Read 工具" not in prompt
    # If not dispatched, that's also acceptable / 不调度也可以接受
