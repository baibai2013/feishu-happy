"""End-of-session outbox auto-send flow for FILES / 会话结束自动发文件流程.

Verify handle_message scans thread.cwd after Claude run and re-uploads new
non-image files (mirrors test_message_handler_outbox.py for images).
验证 handle_message 在 Claude run 结束后扫 cwd 并自动回发新生成非图文件.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from feishu_happy import message_handler
from feishu_happy.config import OutboxConfig


def _stub_router_and_cards(monkeypatch, tmp_path):
    """Common scaffolding: stub cards, router, runner / 卡片+router+runner 桩."""
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())

    thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                       lock=asyncio.Lock(), runner=None)
    runner = MagicMock()
    thread.get_runner.return_value = runner

    router = MagicMock()
    router.resolve = AsyncMock(return_value=(thread, "src"))
    router.global_sema = asyncio.Semaphore(1)
    router.touch = MagicMock()
    monkeypatch.setattr(message_handler, "get_router", lambda: router)
    return thread, runner


@pytest.mark.asyncio
async def test_outbox_sends_new_files(monkeypatch, tmp_path):
    """Claude run creates 2 .md files → send_file_msg called twice (mtime asc).

    Claude 期间生成 2 个 .md,自动调 send_file_msg 2 次,按 mtime 升序."""
    thread, runner = _stub_router_and_cards(monkeypatch, tmp_path)
    monkeypatch.setattr(message_handler, "get_outbox_config",
                        lambda: OutboxConfig(auto_send_images=False,
                                             auto_send_files=True,
                                             max_files_per_session=5,
                                             exclude_exts=[]))

    async def fake_run(*args, **kwargs):
        # write a.md first, then b.md so mtime order is deterministic
        # 先写 a.md 再写 b.md,保证 mtime 升序确定
        Path(kwargs["cwd"], "a.md").write_text("hi a", encoding="utf-8")
        await asyncio.sleep(0.01)
        Path(kwargs["cwd"], "b.md").write_text("hi b", encoding="utf-8")
        return ("done", [], "newsess")
    runner.run = AsyncMock(side_effect=fake_run)

    sent_files: list[str] = []
    monkeypatch.setattr(message_handler, "send_file_msg",
                        lambda _c, _ch, p: sent_files.append(p) or True)

    await message_handler.handle_message(MagicMock(), "chat", "make 2 reports",
                                         sender_id="u", message_id="m", parent_id="")

    assert [Path(p).name for p in sent_files] == ["a.md", "b.md"]


@pytest.mark.asyncio
async def test_outbox_files_disabled(monkeypatch, tmp_path):
    """auto_send_files=false → send_file_msg not invoked / 关闭时不发."""
    thread, runner = _stub_router_and_cards(monkeypatch, tmp_path)
    monkeypatch.setattr(message_handler, "get_outbox_config",
                        lambda: OutboxConfig(auto_send_images=False,
                                             auto_send_files=False))

    async def fake_run(*args, **kwargs):
        Path(kwargs["cwd"], "z.md").write_text("z", encoding="utf-8")
        return ("done", [], "s")
    runner.run = AsyncMock(side_effect=fake_run)

    sent_files: list[str] = []
    monkeypatch.setattr(message_handler, "send_file_msg",
                        lambda _c, _ch, p: sent_files.append(p) or True)

    await message_handler.handle_message(MagicMock(), "chat", "go",
                                         sender_id="u", message_id="m", parent_id="")
    assert sent_files == [], f"expected no file sends, got {sent_files}"


@pytest.mark.asyncio
async def test_outbox_files_respects_max(monkeypatch, tmp_path):
    """5 new files but max_files_per_session=2 → only 2 sent (oldest 2).

    生成 5 个文件但上限 2 → 只发最旧的 2 个."""
    thread, runner = _stub_router_and_cards(monkeypatch, tmp_path)
    monkeypatch.setattr(message_handler, "get_outbox_config",
                        lambda: OutboxConfig(auto_send_images=False,
                                             auto_send_files=True,
                                             max_files_per_session=2,
                                             exclude_exts=[]))

    async def fake_run(*args, **kwargs):
        for i in range(5):
            Path(kwargs["cwd"], f"r{i}.md").write_text(f"r{i}", encoding="utf-8")
            await asyncio.sleep(0.005)
        return ("done", [], "s")
    runner.run = AsyncMock(side_effect=fake_run)

    sent_files: list[str] = []
    monkeypatch.setattr(message_handler, "send_file_msg",
                        lambda _c, _ch, p: sent_files.append(p) or True)

    await message_handler.handle_message(MagicMock(), "chat", "many", sender_id="u",
                                         message_id="m", parent_id="")
    names = [Path(p).name for p in sent_files]
    assert len(names) == 2, f"expected 2 sends, got {len(names)}: {names}"
    assert names == ["r0.md", "r1.md"]


@pytest.mark.asyncio
async def test_outbox_files_send_failure_isolated(monkeypatch, tmp_path):
    """send_file_msg raising on file 1 → file 2 still attempted / 单个失败不阻塞后续."""
    thread, runner = _stub_router_and_cards(monkeypatch, tmp_path)
    monkeypatch.setattr(message_handler, "get_outbox_config",
                        lambda: OutboxConfig(auto_send_images=False,
                                             auto_send_files=True,
                                             max_files_per_session=5,
                                             exclude_exts=[]))

    async def fake_run(*args, **kwargs):
        Path(kwargs["cwd"], "a.md").write_text("a", encoding="utf-8")
        await asyncio.sleep(0.01)
        Path(kwargs["cwd"], "b.md").write_text("b", encoding="utf-8")
        return ("done", [], "s")
    runner.run = AsyncMock(side_effect=fake_run)

    attempts: list[str] = []

    def boom(_c, _ch, p):
        attempts.append(p)
        if Path(p).name == "a.md":
            raise RuntimeError("upload broke")
        return True
    monkeypatch.setattr(message_handler, "send_file_msg", boom)

    await message_handler.handle_message(MagicMock(), "chat", "go", sender_id="u",
                                         message_id="m", parent_id="")
    names = [Path(p).name for p in attempts]
    assert names == ["a.md", "b.md"], f"both should be attempted, got {names}"
