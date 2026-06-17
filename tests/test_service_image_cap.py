"""7 imgs → 6 land + warning card / 7 图截到 6 + 提示卡片."""
# Verify _on_message_inner caps images per message and emits a warning card on overflow
# 验证 _on_message_inner 单消息图数封顶,溢出时回提示卡片
import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest
from feishu_happy import service


@pytest.fixture(autouse=True)
def _reset():
    """Clean cache between tests / 测试间清掉缓存."""
    service._pending_images.clear()
    service._pending_images_at.clear()
    yield
    service._pending_images.clear()
    service._pending_images_at.clear()


def test_image_cap_truncates_and_warns(monkeypatch, red_png):
    """post message with 7 imgs → handle_message gets 6 + warn card sent.
    7 张图的 post 消息 → handle_message 收到 6 张 + 触发提示卡片."""
    # Each image_key downloads to red_png / 任意 image_key 都返回 red_png
    monkeypatch.setattr(service, "download_image",
                        lambda *_: (base64.b64encode(red_png).decode(), "image/png"))

    # Capture coroutine submission instead of running it
    # 截获 run_coroutine_threadsafe 调用,不真正驱动协程
    captured: dict = {}
    def fake_dispatch(coro, loop):
        # coro 已被构造,关掉它防 ResourceWarning
        coro.close()
        return MagicMock()

    async def fake_handle(client, chat_id, text, image_bytes_list=None, **kw):
        # Capture args for assertion / 把入参留给断言
        captured["image_bytes_list"] = image_bytes_list or []
        captured["text"] = text

    monkeypatch.setattr(service, "handle_message", fake_handle)
    # _get_loop 仍可被调用,返回个无所谓的对象
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())
    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe",
                        lambda coro, loop: (captured.update(
                            image_bytes_list=coro.cr_frame.f_locals.get("image_bytes_list"),
                            text=coro.cr_frame.f_locals.get("text"),
                        ) or coro.close() or MagicMock()))

    warns: list[tuple] = []
    monkeypatch.setattr(service, "reply_rich_card",
                        lambda *a, **kw: warns.append((a, kw)))

    # 7 imgs in para1 + text in para2 / 第 1 段 7 张图,第 2 段是文字
    paragraphs = [[{"tag": "img", "image_key": f"k{i}"} for i in range(7)],
                  [{"tag": "text", "text": "what are these"}]]
    msg = SimpleNamespace(
        chat_type="p2p", chat_id="c1", message_id="m1",
        message_type="post", content=json.dumps({"content": paragraphs}),
        mentions=[], parent_id=None,
    )
    sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="u1"))
    data = SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender))

    service._client = MagicMock()
    service._on_message_inner(data)

    assert len(captured.get("image_bytes_list") or []) == 6, \
        f"expected cap=6, got {len(captured.get('image_bytes_list') or [])}"
    # warning card mentions the cap / 提示卡片里有"图片上限"字样
    assert any(
        "超过单消息图片上限" in str(a) or "超过单消息图片上限" in str(kw)
        for a, kw in warns
    ), f"no overflow warning fired; warns={warns}"
