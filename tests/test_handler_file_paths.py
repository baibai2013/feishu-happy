"""handle_message file_paths → prompt injection / handle_message file_paths 注入 prompt 测试.

Verify handle_message wires the file_paths kwarg into the Claude prompt:
- non-empty file_paths: prompt prepends '请用 Read 工具' + abs paths / 头部含 Read 提示和绝对路径
- file_paths None: prompt unchanged (just the user text) / 不传时 prompt 与原 text 一致
- empty text + file_paths: prompt lists files only, no '用户消息:' prefix / 仅文件不带用户消息前缀
"""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from feishu_happy import message_handler


def _stub_card_apis(monkeypatch):
    """Mute all reply/create/patch helpers / 屏蔽卡片 API 调用,避免真发卡."""
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())


def _stub_outbox(monkeypatch):
    """outbox_relay scan stub: skip auto-send / 屏蔽自动外发图片扫描."""
    try:
        from feishu_happy import outbox_relay
        monkeypatch.setattr(outbox_relay, "scan_new_images", lambda *a, **kw: [])
    except ImportError:
        pass


def _make_router(monkeypatch, tmp_path):
    """Build fake router/thread/runner; return runner for assertions.

    构造假 router/thread/runner 流水线,返回 runner 给断言使用."""
    runner = MagicMock()
    runner.run = AsyncMock(return_value=("ok", [], "newsess"))
    thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                      lock=asyncio.Lock(), runner=None)
    thread.get_runner.return_value = runner
    router = MagicMock()
    router.resolve = AsyncMock(return_value=(thread, "src"))
    router.global_sema = asyncio.Semaphore(1)
    router.touch = MagicMock()
    monkeypatch.setattr(message_handler, "get_router", lambda: router)
    return runner


@pytest.mark.asyncio
async def test_file_paths_injected_in_prompt(monkeypatch, tmp_path):
    """Two file_paths → prompt prepends Read instruction + 2 abs paths.

    两条 file_paths → prompt 头部包含 Read 提示和两条绝对路径."""
    _stub_card_apis(monkeypatch); _stub_outbox(monkeypatch)
    runner = _make_router(monkeypatch, tmp_path)

    paths = [Path("/tmp/a.py"), Path("/tmp/b.csv")]
    await message_handler.handle_message(
        MagicMock(), "chat", "请总结",
        sender_id="u", message_id="mid", parent_id="",
        file_paths=paths,
    )

    runner.run.assert_awaited_once()
    prompt = runner.run.await_args.args[0]
    # Read tool prompt + both absolute paths must appear
    # prompt 必含 Read 工具提示与两条绝对路径
    assert "Read 工具" in prompt
    assert "/tmp/a.py" in prompt
    assert "/tmp/b.csv" in prompt
    # original user text preserved
    # 原始用户文本需保留
    assert "请总结" in prompt


@pytest.mark.asyncio
async def test_no_file_paths_unchanged(monkeypatch, tmp_path):
    """file_paths is None → prompt == original text / file_paths=None 时 prompt 即原文."""
    _stub_card_apis(monkeypatch); _stub_outbox(monkeypatch)
    runner = _make_router(monkeypatch, tmp_path)

    await message_handler.handle_message(
        MagicMock(), "chat", "hi",
        sender_id="u", message_id="m", parent_id="",
    )

    prompt = runner.run.await_args.args[0]
    assert prompt == "hi"
    # No Read-tool injection should leak in / 不应混入 file_paths 提示
    assert "Read 工具" not in prompt


@pytest.mark.asyncio
async def test_empty_text_only_files(monkeypatch, tmp_path):
    """text='' + file_paths → prompt lists files only, no '用户消息:' prefix.

    空 text + file_paths → prompt 只列文件,不出现 '用户消息:' 前缀."""
    _stub_card_apis(monkeypatch); _stub_outbox(monkeypatch)
    runner = _make_router(monkeypatch, tmp_path)

    paths = [Path("/tmp/log.txt")]
    await message_handler.handle_message(
        MagicMock(), "chat", "",
        sender_id="u", message_id="m", parent_id="",
        file_paths=paths,
    )

    prompt = runner.run.await_args.args[0]
    assert "/tmp/log.txt" in prompt
    assert "Read 工具" in prompt
    # No "用户消息:" tag when there's no user text
    # 没有用户消息时不应出现 "用户消息:" 标签
    assert "用户消息:" not in prompt
