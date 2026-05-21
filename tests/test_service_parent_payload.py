"""_fetch_parent_payload covers image / post-with-img / interactive parents.
父消息为图/含图富文本/卡片三种情况都正确归一."""
# Verify _fetch_parent_payload returns (text, image_bytes_list) per parent type
# 验证 _fetch_parent_payload 按父消息类型返回 (text, image_bytes_list)
import base64
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
from feishu_happy import service


def _fake_resp(mtype: str, raw: dict):
    m = SimpleNamespace(
        msg_type=mtype, message_type=mtype, message_id="mid",
        body=SimpleNamespace(content=json.dumps(raw)),
    )
    return SimpleNamespace(success=lambda: True, code=0,
                           data=SimpleNamespace(items=[m]))


def test_parent_image(monkeypatch, red_png):
    """parent_id refers to a pure image / 父消息是纯图."""
    service._client = MagicMock()
    service._client.im.v1.message.get.return_value = _fake_resp(
        "image", {"image_key": "k1"}
    )
    monkeypatch.setattr(service, "download_image",
                        lambda *_: (base64.b64encode(red_png).decode(), "image/png"))
    text, imgs = service._fetch_parent_payload("pmid")
    assert text == ""
    assert imgs == [red_png]


def test_parent_post_with_img(monkeypatch, red_png, blue_png):
    """parent_id refers to a post with text + 2 imgs / 父消息是 post 含 2 图."""
    service._client = MagicMock()
    service._client.im.v1.message.get.return_value = _fake_resp("post", {
        "content": [[{"tag": "text", "text": "ctx"}, {"tag": "img", "image_key": "k1"}],
                    [{"tag": "img", "image_key": "k2"}]],
    })
    def fake_dl(_c, _mid, k):
        return (base64.b64encode(red_png if k == "k1" else blue_png).decode(), "image/png")
    monkeypatch.setattr(service, "download_image", fake_dl)
    text, imgs = service._fetch_parent_payload("pmid")
    assert "ctx" in text
    assert imgs == [red_png, blue_png]


def test_parent_interactive(monkeypatch):
    """parent_id refers to a card / 父消息是 interactive 卡片(无图)."""
    service._client = MagicMock()
    service._client.im.v1.message.get.return_value = _fake_resp("interactive", {
        "title": "Hi", "elements": [[{"tag": "text", "text": "from card"}]],
    })
    # cache miss path: lookup_card returns None
    # 不命中卡片缓存,走 _extract_card_text 提文本
    monkeypatch.setattr("feishu_happy.message_handler.lookup_card", lambda _mid: None)
    text, imgs = service._fetch_parent_payload("pmid")
    assert "from card" in text
    assert imgs == []
