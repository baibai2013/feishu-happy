"""MCP tool feishu_list_inbox / 飞书收件箱列表 MCP 工具测试.

Verify scoping (current chat vs all), recency ordering, and the limit cap.
The Lark client is unused; only the inbox_store INBOX_ROOT is monkeypatched
to a tmp_path to keep the test hermetic.
校验作用域(当前 chat / 全部)、按 mtime 倒序、limit 截断.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from feishu_happy import inbox_store
from feishu_happy.tools import feishu_io_tools as tools


def _seed(root: Path, chat_id: str, mid: str, name: str,
          body: bytes = b"hello", mtime: float | None = None) -> Path:
    """Create <root>/<chat_short>/<mid_short>/<name> with a known mtime.

    Mirror the layout inbox_store.ingest_file uses, so the tool can find files
    by scanning two levels down from the root.
    复制 inbox_store 的两级目录布局,便于工具同样的扫描方式找到."""
    chat_short = chat_id[-8:]
    mid_short = mid[-8:]
    d = root / chat_short / mid_short
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_bytes(body)
    if mtime is not None:
        os.utime(f, (mtime, mtime))
        os.utime(d, (mtime, mtime))
    return f


# ── core dispatch ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_list_inbox_default_scope_is_current_chat(tmp_path, monkeypatch):
    """Default scope only returns files under the current chat dir.

    默认 scope=current,其他 chat 的文件不应出现."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    chat = "oc_target_chat_1"
    other = "oc_other_chat_2"
    now = time.time()
    a = _seed(tmp_path, chat, "mid_AAAA1111", "spec.md",
              body=b"# spec", mtime=now)
    b = _seed(tmp_path, other, "mid_BBBB2222", "leaked.md",
              body=b"# nope", mtime=now)
    assert a.is_file() and b.is_file()

    out = await tools.handle_list_inbox(MagicMock(), chat, {})
    assert not out.startswith("ERROR:")
    payload = json.loads(out)
    paths = [item["path"] for item in payload["items"]]
    assert str(a) in paths
    assert str(b) not in paths


@pytest.mark.asyncio
async def test_list_inbox_orders_by_mtime_desc(tmp_path, monkeypatch):
    """Newest file is first / 默认按 mtime 倒序."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    chat = "oc_chat_t"
    base = time.time()
    old = _seed(tmp_path, chat, "mid_OLD12345", "old.md", mtime=base - 1000)
    mid = _seed(tmp_path, chat, "mid_MID12345", "mid.md", mtime=base - 500)
    new = _seed(tmp_path, chat, "mid_NEW12345", "new.md", mtime=base)

    out = await tools.handle_list_inbox(MagicMock(), chat, {})
    payload = json.loads(out)
    paths = [item["path"] for item in payload["items"]]
    assert paths == [str(new), str(mid), str(old)]


@pytest.mark.asyncio
async def test_list_inbox_limit_cap(tmp_path, monkeypatch):
    """limit truncates results / limit 截断."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    chat = "oc_chat_l"
    base = time.time()
    for i in range(5):
        _seed(tmp_path, chat, f"mid_M{i:07d}", f"f{i}.md",
              body=b"x", mtime=base + i)

    out = await tools.handle_list_inbox(MagicMock(), chat, {"limit": 2})
    payload = json.loads(out)
    assert len(payload["items"]) == 2
    # newest two: f4, f3 / 最新两条
    names = [Path(it["path"]).name for it in payload["items"]]
    assert names == ["f4.md", "f3.md"]


@pytest.mark.asyncio
async def test_list_inbox_scope_all(tmp_path, monkeypatch):
    """scope=all returns files from every chat / scope=all 跨 chat."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    base = time.time()
    a = _seed(tmp_path, "oc_chat_AAA", "mid_a1234567", "a.md", mtime=base)
    b = _seed(tmp_path, "oc_chat_BBB", "mid_b1234567", "b.md", mtime=base + 1)

    out = await tools.handle_list_inbox(MagicMock(), "oc_chat_AAA",
                                        {"scope": "all"})
    payload = json.loads(out)
    paths = {item["path"] for item in payload["items"]}
    assert str(a) in paths
    assert str(b) in paths


@pytest.mark.asyncio
async def test_list_inbox_empty_inbox_returns_empty_list(tmp_path, monkeypatch):
    """Empty inbox is not an error, just an empty array.

    空收件箱不报错,返回 items=[]."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    out = await tools.handle_list_inbox(MagicMock(), "oc_x", {})
    payload = json.loads(out)
    assert payload["items"] == []


@pytest.mark.asyncio
async def test_list_inbox_includes_name_size_mtime(tmp_path, monkeypatch):
    """Each item carries name / size / mtime / chat_short / mid_short.

    每条记录包含名称 / 大小 / mtime / chat_short / mid_short,前端友好."""
    monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)

    chat = "oc_chat_meta_test"
    mid = "mid_META9999"
    f = _seed(tmp_path, chat, mid, "doc.md",
              body=b"abcdef", mtime=1700000000.0)
    expected_size = f.stat().st_size

    out = await tools.handle_list_inbox(MagicMock(), chat, {})
    item = json.loads(out)["items"][0]
    assert item["name"] == "doc.md"
    assert item["size"] == expected_size
    assert item["mtime"] == pytest.approx(1700000000.0, abs=1)
    assert item["chat_short"] == chat[-8:]
    assert item["mid_short"] == mid[-8:]


# ── tool registry ─────────────────────────────────────────────────────────────

def test_feishu_list_inbox_in_tool_defs():
    """TOOL_DEFS contains feishu_list_inbox entry / 工具表新增 list_inbox."""
    names = [t.name for t in tools.TOOL_DEFS]
    assert "feishu_list_inbox" in names
