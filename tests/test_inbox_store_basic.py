"""inbox_store.ingest_file() basic landing / inbox_store 落盘基础测试."""
# Verify ingest_file: writes to <root>/<chat_short>/<mid_short>/<name>
# 验证 ingest_file 落盘到 <root>/<chat_short>/<mid_short>/<name>;失败返回 (None, "")
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from feishu_happy import inbox_store


@pytest.fixture(autouse=True)
def _isolated_root(monkeypatch, tmp_path):
    """Pin INBOX_ROOT to tmp_path for every test / 每个测试都把 INBOX_ROOT 钉到 tmp_path."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)


def _patch_dl(monkeypatch, content: bytes | None):
    """Stub download_file_resource: write `content` to save_path (None=fail).

    桩 download_file_resource:把 content 写到 save_path,None 表示失败返回 False."""
    def fake(_client, _mid, _fkey, save_path):
        if content is None:
            return False
        Path(save_path).parent.mkdir(parents=True, exist_ok=True)
        Path(save_path).write_bytes(content)
        return True
    monkeypatch.setattr(inbox_store, "download_file_resource", fake)


def test_ingest_writes_to_inbox(monkeypatch, tmp_path):
    """Happy path: file lands at <chat_short>/<mid_short>/<name> / 落盘路径正确."""
    _patch_dl(monkeypatch, b"hi")
    chat_id = "oc_chat_123abcde"
    message_id = "om_msg_987zyxwv"
    file_meta = {"file_key": "fk", "file_name": "hi.bin", "file_size": 2}
    path, prompt = inbox_store.ingest_file(MagicMock(), message_id, chat_id, file_meta)
    assert path is not None
    assert path.parent.name == message_id[-8:]
    assert path.parent.parent.name == chat_id[-8:]
    assert path.read_bytes() == b"hi"
    assert "绝对路径" in prompt
    assert str(path) in prompt


def test_ingest_returns_none_on_download_fail(monkeypatch):
    """download fails -> (None, "") / 下载失败返回空."""
    _patch_dl(monkeypatch, None)
    file_meta = {"file_key": "fk", "file_name": "x.bin", "file_size": 0}
    path, prompt = inbox_store.ingest_file(MagicMock(), "mid", "chat", file_meta)
    assert path is None
    assert prompt == ""


def test_ingest_chinese_filename(monkeypatch):
    """Chinese filenames preserved end-to-end / 中文文件名透传无 mojibake."""
    _patch_dl(monkeypatch, b"\xe4\xbd\xa0\xe5\xa5\xbd")  # "你好"
    file_meta = {"file_key": "fk", "file_name": "月报.pdf", "file_size": 6}
    path, prompt = inbox_store.ingest_file(MagicMock(), "mid", "chat", file_meta)
    assert path is not None
    assert path.name == "月报.pdf"
    assert "月报.pdf" in prompt


def test_ingest_filename_with_spaces(monkeypatch):
    """Filenames with spaces stay intact / 带空格的文件名不被转义."""
    _patch_dl(monkeypatch, b"x")
    file_meta = {"file_key": "fk", "file_name": "my report 2026.csv", "file_size": 1}
    path, prompt = inbox_store.ingest_file(MagicMock(), "mid", "chat", file_meta)
    assert path is not None
    assert path.exists()
    assert path.name == "my report 2026.csv"
    assert "my report 2026.csv" in prompt
