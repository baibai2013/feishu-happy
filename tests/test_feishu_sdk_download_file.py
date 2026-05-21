"""SDK download_file_resource() / SDK 文件资源下载测试."""
# Verify download_file_resource: success / failure / parent dir / exception
# 验证下载成功 / 失败 / 父目录创建 / 异常吞掉返回 False
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock

from feishu_happy.feishu_sdk import download_file_resource


def _fake_client(success: bool, data: bytes | None = b"hello", code: str = "0", msg: str = "ok",
                 exc: Exception | None = None):
    """Build a fake lark client whose message_resource.get returns canned response.

    构造一个假的 lark 客户端,让 message_resource.get 返回预设响应或抛异常.
    """
    client = MagicMock()
    resp = MagicMock()
    resp.success.return_value = success
    resp.code = code
    resp.msg = msg
    resp.file = BytesIO(data) if (success and data is not None) else None
    if exc is not None:
        client.im.v1.message_resource.get.side_effect = exc
    else:
        client.im.v1.message_resource.get.return_value = resp
    return client


def test_download_success(tmp_path):
    """resp.file bytes are written to save_path / 成功路径字节级写盘."""
    client = _fake_client(success=True, data=b"hello")
    save_path = tmp_path / "out.bin"
    ok = download_file_resource(client, "mid", "fkey", save_path)
    assert ok is True
    assert save_path.read_bytes() == b"hello"


def test_download_failure_returns_false(tmp_path):
    """success=False -> False, no file written / 失败时不写盘."""
    client = _fake_client(success=False, data=None, code="404", msg="not found")
    save_path = tmp_path / "miss.bin"
    ok = download_file_resource(client, "mid", "fkey", save_path)
    assert ok is False
    assert not save_path.exists()


def test_download_creates_parent_dir(tmp_path):
    """nested parent dirs are auto-created / 自动建多层父目录."""
    client = _fake_client(success=True, data=b"x" * 16)
    save_path = tmp_path / "a" / "b" / "c" / "f.pdf"
    ok = download_file_resource(client, "mid", "fkey", save_path)
    assert ok is True
    assert save_path.is_file()
    assert save_path.read_bytes() == b"x" * 16


def test_download_exception_caught(tmp_path):
    """SDK exception -> returns False, no propagate / 异常被吞,返回 False."""
    client = _fake_client(success=False, exc=RuntimeError("boom"))
    save_path = tmp_path / "x.bin"
    ok = download_file_resource(client, "mid", "fkey", save_path)
    assert ok is False
    assert not save_path.exists()
