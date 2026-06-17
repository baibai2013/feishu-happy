"""inbox_store idempotency / inbox_store 幂等测试.

Same chat_id + message_id + file_name → second ingest_file call must NOT
re-invoke download_file_resource, but still returns the same (path, prompt).
同 chat + 同 message + 同 file_name 第二次调用不应重复下载;但路径/prompt 一致.
"""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from feishu_happy import inbox_store


@pytest.fixture(autouse=True)
def _isolated_root(monkeypatch, tmp_path):
    """Pin INBOX_ROOT to tmp_path / 钉根目录到 tmp_path."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)


def _patch_dl_counting(monkeypatch, content: bytes):
    """Stub download with a call counter / 桩 download 并记账调用次数."""
    calls: list[Path] = []

    def fake(_client, _mid, _fkey, save_path):
        calls.append(Path(save_path))
        Path(save_path).parent.mkdir(parents=True, exist_ok=True)
        Path(save_path).write_bytes(content)
        return True

    monkeypatch.setattr(inbox_store, "download_file_resource", fake)
    return calls


def test_repeat_ingest_same_mid_skips_download(monkeypatch):
    """Second ingest with identical ids does not re-download / 同 ids 第二次不下载."""
    calls = _patch_dl_counting(monkeypatch, b"v1")
    chat_id = "oc_xxxxxxx_chatA"
    message_id = "om_xxxxxxx_msg11"
    file_meta = {"file_key": "fk", "file_name": "a.py", "file_size": 2}

    p1, prompt1 = inbox_store.ingest_file(MagicMock(), message_id, chat_id, file_meta)
    p2, prompt2 = inbox_store.ingest_file(MagicMock(), message_id, chat_id, file_meta)

    assert len(calls) == 1
    assert p1 == p2
    assert prompt1 == prompt2
    assert p1.read_bytes() == b"v1"


def test_different_mid_redownloads(monkeypatch):
    """Different message_id → different path → fresh download / 不同 mid 重下."""
    calls = _patch_dl_counting(monkeypatch, b"x")
    chat_id = "oc_xxxxxxx_chatA"
    file_meta = {"file_key": "fk", "file_name": "a.py", "file_size": 1}

    p1, _ = inbox_store.ingest_file(MagicMock(), "om_aaaaaa_msg111", chat_id, file_meta)
    p2, _ = inbox_store.ingest_file(MagicMock(), "om_bbbbbb_msg222", chat_id, file_meta)

    assert len(calls) == 2
    assert p1 != p2
    assert p1.exists() and p2.exists()
