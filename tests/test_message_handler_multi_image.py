"""handle_message wires image_bytes_list → multi save_temp_image → runner.run image_paths.
多图按顺序落盘,Claude run 收到等长 image_paths."""
# Verify handle_message: list[bytes] → list of temp paths → runner.run(image_paths=...)
# 验证 handle_message: list[bytes] → 多个临时文件 → runner.run 收到等长 image_paths
import asyncio
from unittest.mock import AsyncMock, MagicMock
import pytest
from feishu_happy import message_handler


@pytest.mark.asyncio
async def test_multi_images_become_paths(monkeypatch, red_png, blue_png, tmp_path):
    """3 imgs → 3 saved files → runner.run gets 3 paths / 3 张图 → 3 路径."""
    saved: list[str] = []
    def fake_save(b: bytes) -> str:
        # Each blob writes to its own file, returns path / 每段 bytes 落到独立文件
        p = tmp_path / f"img_{len(saved)}.jpg"
        p.write_bytes(b)
        saved.append(str(p))
        return str(p)
    monkeypatch.setattr(message_handler, "save_temp_image", fake_save)
    monkeypatch.setattr(message_handler, "compress_image", lambda b: b)

    # Stub all card APIs / 屏蔽卡片 API 调用
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())

    # outbox_relay may not exist yet (Task 8) / outbox 模块还没建,容忍 ImportError
    try:
        from feishu_happy import outbox_relay
        monkeypatch.setattr(outbox_relay, "scan_new_images", lambda *a, **kw: [])
    except ImportError:
        pass

    # Fake thread + runner via thread_router / 用假 router 让 resolve 返回桩 thread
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

    await message_handler.handle_message(
        MagicMock(), "chat", "describe these",
        image_bytes_list=[red_png, blue_png, red_png],
        sender_id="u", message_id="mid", parent_id="",
    )
    runner.run.assert_awaited_once()
    kwargs = runner.run.await_args.kwargs
    assert len(kwargs["image_paths"]) == 3
    assert all(p in saved for p in kwargs["image_paths"])


@pytest.mark.asyncio
async def test_no_images_passes_empty_list(monkeypatch, tmp_path):
    """Text-only message: image_paths == [] / 纯文本调用空 list."""
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cardmid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())
    try:
        from feishu_happy import outbox_relay
        monkeypatch.setattr(outbox_relay, "scan_new_images", lambda *a, **kw: [])
    except ImportError:
        pass
    runner = MagicMock()
    runner.run = AsyncMock(return_value=("ok", [], "s2"))
    thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                      lock=asyncio.Lock(), runner=None)
    thread.get_runner.return_value = runner
    router = MagicMock()
    router.resolve = AsyncMock(return_value=(thread, "src"))
    router.global_sema = asyncio.Semaphore(1)
    router.touch = MagicMock()
    monkeypatch.setattr(message_handler, "get_router", lambda: router)

    await message_handler.handle_message(MagicMock(), "chat", "hi",
                                          sender_id="u", message_id="m", parent_id="")
    kwargs = runner.run.await_args.kwargs
    assert kwargs["image_paths"] == []
