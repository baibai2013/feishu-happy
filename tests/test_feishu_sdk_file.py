"""feishu_sdk.upload_file / send_file_msg tests / 飞书文件上传与发送测试.

Verify the file-send pair cherry-picked from company sender.py:
- upload_file: ext → file_type mapping, 30MB cap, missing-file safety
  / 上传:扩展名映射、30MB 上限、文件缺失保护
- send_file_msg: chains upload_file + message.create, with optional caption
  / 发送:串联上传 + 消息,可选 caption,caption 失败不影响主流程
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from feishu_happy import feishu_sdk


# ── helpers ────────────────────────────────────────────────────────────────────

FIXTURE_PDF = Path(__file__).parent / "fixtures" / "sample.pdf"


def _make_client(*, file_key: str | None = "file_xxx",
                 msg_ok: bool = True) -> MagicMock:
    """Build a fake lark.Client with file.create + message.create stubs.

    构造假 lark.Client:file.create 返回 file_key,message.create 返回 success."""
    client = MagicMock()

    file_resp = MagicMock()
    file_resp.success.return_value = file_key is not None
    file_resp.code = 0 if file_key else 99
    file_resp.msg = "ok" if file_key else "boom"
    file_resp.data = SimpleNamespace(file_key=file_key) if file_key else None
    client.im.v1.file.create.return_value = file_resp

    msg_resp = MagicMock()
    msg_resp.success.return_value = msg_ok
    msg_resp.code = 0 if msg_ok else 99
    msg_resp.msg = "ok" if msg_ok else "rejected"
    client.im.v1.message.create.return_value = msg_resp

    return client


# ── upload_file tests ─────────────────────────────────────────────────────────

def test_upload_file_ok(tmp_path):
    """Real fixture pdf → file_key returned + file_type='pdf' on the request body.

    用真实 fixture pdf 上传,返回 file_key,且 body.file_type == 'pdf'."""
    client = _make_client(file_key="file_ok123")
    fk = feishu_sdk.upload_file(client, str(FIXTURE_PDF))
    assert fk == "file_ok123"

    client.im.v1.file.create.assert_called_once()
    req = client.im.v1.file.create.call_args.args[0]
    # body is wrapped inside CreateFileRequest; introspect via internal attr
    # body 在 CreateFileRequest 内部,用 vars()/getattr 提取
    body = getattr(req, "request_body", None) or getattr(req, "body", None)
    assert body is not None, f"could not find body on request: {vars(req)}"
    assert getattr(body, "file_type", None) == "pdf"


def test_upload_file_oversize(tmp_path, monkeypatch):
    """31MB file → returns None and SDK is NOT called / 31MB 文件返回 None,SDK 不调用."""
    big = tmp_path / "big.pdf"
    big.write_bytes(b"\x00" * 100)  # real bytes don't matter — we mock stat

    real_stat = Path.stat

    def fake_stat(self, *a, **kw):
        if self == big:
            # st_mode bits include S_IFREG (0o100000) so is_file() still True
            # 含 S_IFREG 让 is_file() 仍然返回 True / 否则 is_file 内部 stat 调用失败
            return SimpleNamespace(st_size=31 * 1024 * 1024, st_mode=0o100644)
        return real_stat(self, *a, **kw)

    monkeypatch.setattr(Path, "stat", fake_stat)

    client = _make_client()
    result = feishu_sdk.upload_file(client, str(big))
    assert result is None
    client.im.v1.file.create.assert_not_called()


def test_upload_file_extension_mapping(tmp_path):
    """4 different exts → file_types = ['xls', 'doc', 'pdf', 'stream'] in order.

    .csv→xls, .docx→doc, .pdf→pdf, .bin→stream(默认兜底)."""
    paths_and_expected = [
        (tmp_path / "a.csv", "xls"),
        (tmp_path / "b.docx", "doc"),
        (tmp_path / "c.pdf", "pdf"),
        (tmp_path / "d.bin", "stream"),
    ]
    for p, _ in paths_and_expected:
        p.write_bytes(b"hello world")

    client = _make_client(file_key="file_x")
    captured_types: list[str] = []
    real_create = client.im.v1.file.create

    def spy(req):
        body = getattr(req, "request_body", None) or getattr(req, "body", None)
        captured_types.append(getattr(body, "file_type", None))
        return real_create.return_value
    client.im.v1.file.create = spy

    for p, _ in paths_and_expected:
        feishu_sdk.upload_file(client, str(p))

    assert captured_types == ["xls", "doc", "pdf", "stream"]


def test_upload_file_missing(tmp_path):
    """Non-existent path → None + SDK not called / 路径不存在返回 None,不调 SDK."""
    client = _make_client()
    result = feishu_sdk.upload_file(client, str(tmp_path / "nope.pdf"))
    assert result is None
    client.im.v1.file.create.assert_not_called()


# ── send_file_msg tests ───────────────────────────────────────────────────────

def test_send_file_msg_ok(tmp_path, monkeypatch):
    """Happy path: upload_file→file_key + message.create with file_key in content.

    顺利路径:上传拿 file_key,发消息 content 含 file_key,返回 True."""
    client = _make_client(file_key="file_abc", msg_ok=True)
    p = tmp_path / "report.pdf"
    p.write_bytes(b"%PDF-1.4\n")

    ok = feishu_sdk.send_file_msg(client, "oc_chatX", str(p))
    assert ok is True
    client.im.v1.message.create.assert_called_once()

    req = client.im.v1.message.create.call_args.args[0]
    body = getattr(req, "request_body", None) or getattr(req, "body", None)
    content_json = getattr(body, "content", None)
    parsed = json.loads(content_json)
    assert parsed.get("file_key") == "file_abc"


def test_send_file_msg_upload_fail(tmp_path, monkeypatch):
    """upload_file returns None → overall False, message.create NOT invoked.

    上传失败时,整体返回 False,且 message.create 未调用."""
    monkeypatch.setattr(feishu_sdk, "upload_file", lambda c, p: None)
    client = _make_client()
    p = tmp_path / "x.pdf"
    p.write_bytes(b"%PDF-1.4\n")

    ok = feishu_sdk.send_file_msg(client, "oc_chatX", str(p))
    assert ok is False
    client.im.v1.message.create.assert_not_called()


def test_send_file_msg_with_caption(tmp_path, monkeypatch):
    """caption set → message.create invoked twice (file + text).

    带 caption 时,message.create 调用 2 次:file 一次 + text 一次."""
    client = _make_client(file_key="file_cap", msg_ok=True)
    p = tmp_path / "doc.md"
    p.write_bytes(b"# hi")

    ok = feishu_sdk.send_file_msg(client, "oc_chatX", str(p), caption="see attached")
    assert ok is True
    assert client.im.v1.message.create.call_count == 2


def test_send_file_msg_caption_failure_isolated(tmp_path, monkeypatch):
    """caption send raises → overall still True (file already delivered).

    caption 抛异常,主返回值仍 True(file 消息已成功)."""
    client = _make_client(file_key="file_iso", msg_ok=True)
    p = tmp_path / "doc.md"
    p.write_bytes(b"# hi")

    def boom(*a, **kw):
        raise RuntimeError("net down")
    monkeypatch.setattr(feishu_sdk, "send_text", boom)

    ok = feishu_sdk.send_file_msg(client, "oc_chatX", str(p), caption="caption")
    assert ok is True
