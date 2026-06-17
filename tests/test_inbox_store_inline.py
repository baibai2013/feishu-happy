"""inbox_store inline text inlining / inbox_store inline 文本测试."""
# Verify ingest_file inlines small text files into the prompt snippet,
# truncates large ones, and skips binaries / unknown extensions.
# 验证 ingest_file 把小文本文件 inline 进 prompt;大文件截断;二进制 / 未知扩展跳过.
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from feishu_happy import inbox_store


@pytest.fixture(autouse=True)
def _isolated_root(monkeypatch, tmp_path):
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)


def _patch_dl(monkeypatch, content: bytes):
    """Stub download_file_resource to write a fixed payload / 桩 download 写固定字节."""
    def fake(_client, _mid, _fkey, save_path):
        Path(save_path).parent.mkdir(parents=True, exist_ok=True)
        Path(save_path).write_bytes(content)
        return True
    monkeypatch.setattr(inbox_store, "download_file_resource", fake)


def _ingest(name: str):
    return inbox_store.ingest_file(MagicMock(), "msgid", "chatid",
                                   {"file_key": "k", "file_name": name, "file_size": 0})


def test_inline_small_text_full(monkeypatch):
    """200B .py inlined whole / 200 字节 .py 全部 inline."""
    body = b"# tiny module\nprint('ok')\n" * 5
    _patch_dl(monkeypatch, body)
    _, prompt = _ingest("a.py")
    assert "【文件内容】" in prompt
    assert "print('ok')" in prompt


def test_inline_large_text_truncated(monkeypatch):
    """16KB .md truncated to ~8KB with marker / 16KB 截断到 8KB 加省略提示."""
    body = ("hello world " * 2000).encode("utf-8")  # ~24KB > 8KB but < 32KB
    _patch_dl(monkeypatch, body)
    _, prompt = _ingest("notes.md")
    assert "【文件内容】" in prompt
    assert "(截断" in prompt
    # snippet should not contain the full 24KB
    assert len(prompt) < 24 * 1024


def test_inline_binary_skipped(monkeypatch):
    """.bin not in TEXT_EXTS -> no inline / 二进制扩展不 inline."""
    _patch_dl(monkeypatch, b"\x00\x01\x02\x03" * 25)
    _, prompt = _ingest("blob.bin")
    assert "【文件内容】" not in prompt


def test_inline_unknown_ext_skipped(monkeypatch):
    """.xyz not in TEXT_EXTS -> no inline / 未知扩展不 inline."""
    _patch_dl(monkeypatch, b"plain text")
    _, prompt = _ingest("data.xyz")
    assert "【文件内容】" not in prompt


def test_inline_too_big_for_text_ext(monkeypatch):
    """.log > 32KB skipped (over read cap) / .log 超 32KB 不 inline."""
    body = b"x" * (50 * 1024)
    _patch_dl(monkeypatch, body)
    _, prompt = _ingest("server.log")
    assert "【文件内容】" not in prompt


def test_inline_chinese_content(monkeypatch):
    """UTF-8 Chinese content survives inline / UTF-8 中文 inline 不乱码."""
    _patch_dl(monkeypatch, "你好世界\n".encode("utf-8"))
    _, prompt = _ingest("hello.txt")
    assert "你好世界" in prompt
