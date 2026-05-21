"""post-multi-image collection / post 多图收集 测试."""
# Verify _collect_post helper extracts texts/images/quotes in order
# 验证 _collect_post helper 按顺序收集 texts、images、quotes
import json
import base64
from unittest.mock import MagicMock
from feishu_happy import service


def test_collect_post_images_multi(monkeypatch, red_png, blue_png):
    """post with 2 imgs returns both bytes in order / 2 张图按顺序收集."""
    # mock download_image returning b64 of png based on image_key
    # 用 image_key 区分两张图,按顺序返回 png bytes
    def fake_download(_client, _mid, key):
        return (base64.b64encode(red_png if key == "k1" else blue_png).decode(), "image/png")
    monkeypatch.setattr(service, "download_image", fake_download)

    content = json.dumps({"content": [
        [{"tag": "text", "text": "look at "}, {"tag": "img", "image_key": "k1"}],
        [{"tag": "img", "image_key": "k2"}, {"tag": "text", "text": " and "}],
    ]})
    texts, imgs, quotes, files = service._collect_post(MagicMock(), "mid", json.loads(content))
    assert files == []
    assert "look at" in "".join(texts)
    assert imgs == [red_png, blue_png]
    assert quotes == []


def test_collect_post_quote(monkeypatch):
    """post quote text bubbles up / 引用文本被收集."""
    monkeypatch.setattr(service, "download_image", lambda *a, **kw: ("", ""))
    content = json.loads(json.dumps({"content": [
        [{"tag": "quote", "content": "previous reply"}],
        [{"tag": "text", "text": "now my q"}],
    ]}))
    texts, imgs, quotes, files = service._collect_post(MagicMock(), "mid", content)
    assert quotes == ["previous reply"]
    assert files == []
    assert "now my q" in "".join(texts)
    assert imgs == []
