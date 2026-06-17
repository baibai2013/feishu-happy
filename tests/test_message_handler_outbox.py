"""End-to-session outbox auto-send flow / 会话结束自动发图流程."""
# Verify handle_message scans thread.cwd after Claude run and re-uploads new images
# 验证 handle_message 在 Claude run 结束后扫 cwd 并自动回发新生成图片
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from feishu_happy import message_handler


def _png(p: Path):
    """4x4 green PNG / 4x4 绿 PNG."""
    Image.new("RGB", (4, 4), (0, 200, 0)).save(p, format="PNG")


@pytest.mark.asyncio
async def test_outbox_sends_new_images(monkeypatch, tmp_path):
    """Claude session creates 2 png → bot calls send_image_file twice / 自动 2 张."""
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())

    # Stub outbox config: enabled, cap=5, no excludes
    # 桩 outbox 配置:开启 + 上限 5 + 无排除
    from feishu_happy.config import OutboxConfig
    monkeypatch.setattr(message_handler, "get_outbox_config",
                        lambda: OutboxConfig(auto_send_images=True,
                                             max_images_per_session=5,
                                             exclude_exts=[]))

    # During the fake run, write 2 new pngs / fake_run 期间往 cwd 写 2 张图
    async def fake_run(*args, **kwargs):
        for n in ("a.png", "b.png"):
            _png(Path(kwargs["cwd"]) / n)
        return ("done", [], "newsess")

    runner = MagicMock()
    runner.run = AsyncMock(side_effect=fake_run)
    thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                      lock=asyncio.Lock(), runner=None)
    thread.get_runner.return_value = runner
    router = MagicMock()
    router.resolve = AsyncMock(return_value=(thread, "src"))
    router.global_sema = asyncio.Semaphore(1)
    router.touch = MagicMock()
    monkeypatch.setattr(message_handler, "get_router", lambda: router)

    sent: list[str] = []
    monkeypatch.setattr(message_handler, "send_image_file",
                        lambda _c, _ch, p: sent.append(p))

    await message_handler.handle_message(MagicMock(), "chat", "make 2 charts",
                                         sender_id="u", message_id="m", parent_id="")
    assert len(sent) == 2, f"expected 2 outbox sends, got {len(sent)}: {sent}"
    assert all(s.endswith(".png") for s in sent)


@pytest.mark.asyncio
async def test_outbox_disabled(monkeypatch, tmp_path):
    """auto_send_images=false → no upload / 关掉时不发."""
    monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cid"))
    monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cid"))
    monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())
    from feishu_happy.config import OutboxConfig
    monkeypatch.setattr(message_handler, "get_outbox_config",
                        lambda: OutboxConfig(auto_send_images=False))

    async def fake_run(*args, **kwargs):
        _png(Path(kwargs["cwd"]) / "z.png")
        return ("done", [], "s")

    runner = MagicMock()
    runner.run = AsyncMock(side_effect=fake_run)
    thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                      lock=asyncio.Lock(), runner=None)
    thread.get_runner.return_value = runner
    router = MagicMock()
    router.resolve = AsyncMock(return_value=(thread, "src"))
    router.global_sema = asyncio.Semaphore(1)
    router.touch = MagicMock()
    monkeypatch.setattr(message_handler, "get_router", lambda: router)

    sent: list[str] = []
    monkeypatch.setattr(message_handler, "send_image_file",
                        lambda _c, _ch, p: sent.append(p))

    await message_handler.handle_message(MagicMock(), "chat", "go",
                                         sender_id="u", message_id="m", parent_id="")
    assert sent == [], f"expected no outbox sends, got {sent}"
