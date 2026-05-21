"""MCP tool feishu_send_image / 飞书发送图片 MCP 工具测试.

Verify path / extension / size validation and the SDK call wiring of
feishu_io_tools.handle_send_image. The Lark client is stubbed; only the
SDK shim is monkeypatched.
校验图片路径/扩展/大小,以及对 feishu_sdk.send_image_msg 的转发.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from feishu_happy.tools import feishu_io_tools as tools


# ── path / extension / size validation ────────────────────────────────────────

def test_validate_image_path_must_be_absolute():
    """Relative path → err / 相对路径报错."""
    p, err = tools._validate_send_image_path("foo.png")
    assert p is None
    assert "absolute" in (err or "").lower()


def test_validate_image_extension_allowlist(tmp_path):
    """.png OK, .pdf rejected (image-only allowlist) / 仅图片后缀通过."""
    png = tmp_path / "ok.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n_fake_")
    p, err = tools._validate_send_image_path(str(png))
    assert err is None
    assert p == png

    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    p2, err2 = tools._validate_send_image_path(str(pdf))
    assert p2 is None
    assert "allowlist" in (err2 or "").lower()


def test_validate_image_size_cap(tmp_path, monkeypatch):
    """11MB image → err (10MB cap) / 11MB 图片超 10MB 上限报错."""
    big = tmp_path / "big.jpg"
    big.write_bytes(b"\xff\xd8\xff\xe0_fake")

    real_stat = Path.stat

    def fake_stat(self, *a, **kw):
        if self == big:
            # st_mode includes S_IFREG so is_file() still works.
            # st_mode 含 S_IFREG 让 is_file() 仍 True.
            return SimpleNamespace(st_size=11 * 1024 * 1024, st_mode=0o100644)
        return real_stat(self, *a, **kw)
    monkeypatch.setattr(Path, "stat", fake_stat)

    p, err = tools._validate_send_image_path(str(big))
    assert p is None
    assert "10mb" in (err or "").lower()


def test_validate_image_empty_rejected(tmp_path):
    """0-byte allowed-ext image → err / 空图被拒."""
    empty = tmp_path / "blank.png"
    empty.write_bytes(b"")
    p, err = tools._validate_send_image_path(str(empty))
    assert p is None
    assert "empty" in (err or "").lower()


# ── handler dispatch ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_handle_send_image_calls_sdk(tmp_path, monkeypatch):
    """SDK returns True → handle returns "ok".

    SDK 返回 True 时 handle 返回 "ok"."""
    from feishu_happy import feishu_sdk

    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n_fake_")

    captured: dict = {}

    def fake_send(client, chat_id, image_path):
        captured["chat_id"] = chat_id
        captured["image_path"] = image_path
        return True
    monkeypatch.setattr(feishu_sdk, "send_image_msg", fake_send, raising=False)

    out = await tools.handle_send_image(MagicMock(), "oc_x",
                                        {"path": str(img)})
    assert out == "ok"
    assert captured["chat_id"] == "oc_x"
    assert captured["image_path"] == str(img)


@pytest.mark.asyncio
async def test_handle_send_image_sdk_failure(tmp_path, monkeypatch):
    """SDK returns False → handle returns ERROR string.

    SDK 返回 False 时 handle 返回明确错误."""
    from feishu_happy import feishu_sdk

    img = tmp_path / "shot.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0_fake")
    monkeypatch.setattr(feishu_sdk, "send_image_msg",
                        lambda *a, **kw: False, raising=False)

    out = await tools.handle_send_image(MagicMock(), "oc_x", {"path": str(img)})
    assert out.startswith("ERROR:")
    assert "rejected" in out.lower()


@pytest.mark.asyncio
async def test_handle_send_image_validation_error_no_sdk_call(monkeypatch):
    """Bad path → SDK never called / 校验失败时 SDK 不被调用."""
    from feishu_happy import feishu_sdk
    called = []
    monkeypatch.setattr(feishu_sdk, "send_image_msg",
                        lambda *a, **kw: called.append(1) or True,
                        raising=False)
    out = await tools.handle_send_image(MagicMock(), "oc_x",
                                        {"path": "rel.png"})
    assert out.startswith("ERROR:")
    assert called == []


# ── tool registry ─────────────────────────────────────────────────────────────

def test_feishu_send_image_in_tool_defs():
    """TOOL_DEFS contains feishu_send_image entry / 工具表新增 send_image."""
    names = [t.name for t in tools.TOOL_DEFS]
    assert "feishu_send_image" in names


# ── new SDK helper send_image_msg ─────────────────────────────────────────────

def test_send_image_msg_returns_true_when_send_succeeds(monkeypatch, tmp_path):
    """send_image_msg returns True only when both upload + message create succeed.

    上传成功 + 消息发送成功 → True."""
    from feishu_happy import feishu_sdk

    img = tmp_path / "ok.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n_fake_")

    monkeypatch.setattr(feishu_sdk, "upload_image",
                        lambda c, p: "img_key_xyz")

    fake_resp = SimpleNamespace(success=lambda: True, code=0, msg="ok")
    fake_message = SimpleNamespace(create=lambda req: fake_resp)
    fake_v1 = SimpleNamespace(message=fake_message)
    fake_im = SimpleNamespace(v1=fake_v1)
    fake_client = SimpleNamespace(im=fake_im)

    assert feishu_sdk.send_image_msg(fake_client, "oc_x", str(img)) is True


def test_send_image_msg_returns_false_when_upload_fails(monkeypatch, tmp_path):
    """upload_image returns None → send_image_msg returns False (no msg send).

    upload_image 失败 → 不发消息,直接 False."""
    from feishu_happy import feishu_sdk

    img = tmp_path / "ok.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n_fake_")

    monkeypatch.setattr(feishu_sdk, "upload_image", lambda c, p: None)
    sentinel = []
    fake_message = SimpleNamespace(
        create=lambda req: sentinel.append(1) or SimpleNamespace(success=lambda: True))
    fake_client = SimpleNamespace(im=SimpleNamespace(v1=SimpleNamespace(message=fake_message)))

    assert feishu_sdk.send_image_msg(fake_client, "oc_x", str(img)) is False
    assert sentinel == []
