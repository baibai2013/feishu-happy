"""MCP tool feishu_send_file / 飞书发送文件 MCP 工具测试.

Verify path / extension / size validation and the SDK call wiring of
feishu_io_tools.handle_send_file. The Lark client is stubbed; only the
SDK shim is monkeypatched.
校验路径/扩展/大小校验,以及对 feishu_sdk.send_file_msg 的转发.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from feishu_happy.tools import feishu_io_tools as tools


# ── path / extension / size validation ────────────────────────────────────────

def test_validate_path_must_be_absolute(tmp_path):
    """Relative path → err / 相对路径报错."""
    rel = "report.md"
    p, err = tools._validate_send_file_path(rel)
    assert p is None
    assert "absolute" in (err or "").lower()


def test_validate_extension_allowlist(tmp_path):
    """.md OK, .exe rejected / .md 通过 .exe 拒绝."""
    md = tmp_path / "ok.md"
    md.write_bytes(b"# ok")
    p, err = tools._validate_send_file_path(str(md))
    assert err is None
    assert p == md

    exe = tmp_path / "x.exe"
    exe.write_bytes(b"MZ\x00")
    p2, err2 = tools._validate_send_file_path(str(exe))
    assert p2 is None
    assert "allowlist" in (err2 or "").lower()


def test_validate_extension_denylist(tmp_path):
    """.env always rejected even though some configs put it in allowlist.

    .env 永远被拒,黑名单优先于白名单."""
    env = tmp_path / "secrets.env"
    env.write_bytes(b"DB_PASS=123")
    p, err = tools._validate_send_file_path(str(env))
    assert p is None
    assert "deny" in (err or "").lower()


def test_validate_size_cap(tmp_path, monkeypatch):
    """31MB file → err / 31MB 文件超 30MB 上限报错."""
    big = tmp_path / "big.pdf"
    big.write_bytes(b"\x00" * 16)

    real_stat = Path.stat

    def fake_stat(self, *a, **kw):
        if self == big:
            # st_mode includes S_IFREG so is_file() still works
            # st_mode 含 S_IFREG 让 is_file() 仍 True
            return SimpleNamespace(st_size=31 * 1024 * 1024, st_mode=0o100644)
        return real_stat(self, *a, **kw)
    monkeypatch.setattr(Path, "stat", fake_stat)

    p, err = tools._validate_send_file_path(str(big))
    assert p is None
    assert "30mb" in (err or "").lower()


def test_validate_empty_file_rejected(tmp_path):
    """0-byte allowed-ext file → err / 空文件被拒."""
    empty = tmp_path / "blank.md"
    empty.write_bytes(b"")
    p, err = tools._validate_send_file_path(str(empty))
    assert p is None
    assert "empty" in (err or "").lower()


# ── handler dispatch ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_handle_send_file_calls_sdk(tmp_path, monkeypatch):
    """SDK returns True → handle returns "ok"; caption is forwarded.

    SDK 返回 True 时 handle 返回 "ok",caption 透传."""
    from feishu_happy import feishu_sdk

    md = tmp_path / "report.md"
    md.write_bytes(b"# hi")

    captured: dict = {}

    def fake_send(client, chat_id, file_path, caption=None):
        captured["chat_id"] = chat_id
        captured["file_path"] = file_path
        captured["caption"] = caption
        return True
    monkeypatch.setattr(feishu_sdk, "send_file_msg", fake_send)

    out = await tools.handle_send_file(MagicMock(), "oc_x",
                                       {"path": str(md), "caption": "hi there"})
    assert out == "ok"
    assert captured["chat_id"] == "oc_x"
    assert captured["file_path"] == str(md)
    assert captured["caption"] == "hi there"


@pytest.mark.asyncio
async def test_handle_send_file_sdk_failure(tmp_path, monkeypatch):
    """SDK returns False → handle returns explicit ERROR string.

    SDK 返回 False 时 handle 返回明确错误."""
    from feishu_happy import feishu_sdk

    md = tmp_path / "report.md"
    md.write_bytes(b"# hi")
    monkeypatch.setattr(feishu_sdk, "send_file_msg",
                        lambda *a, **kw: False)

    out = await tools.handle_send_file(MagicMock(), "oc_x", {"path": str(md)})
    assert out.startswith("ERROR:")
    assert "rejected" in out.lower()


@pytest.mark.asyncio
async def test_handle_send_file_validation_error_no_sdk_call(monkeypatch):
    """Bad path → SDK never called / 校验失败时 SDK 不被调用."""
    from feishu_happy import feishu_sdk
    called = []
    monkeypatch.setattr(feishu_sdk, "send_file_msg",
                        lambda *a, **kw: called.append(1) or True)
    out = await tools.handle_send_file(MagicMock(), "oc_x",
                                       {"path": "relative.md"})
    assert out.startswith("ERROR:")
    assert called == []


# ── tool registry ─────────────────────────────────────────────────────────────

def test_feishu_send_file_in_tool_defs():
    """TOOL_DEFS now contains a 'feishu_send_file' Tool entry / 工具表新增 send_file."""
    names = [t.name for t in tools.TOOL_DEFS]
    assert "feishu_send_file" in names
