"""config: [outbox] auto_send_files + max_files + [mcp] enabled / 配置 MVP-3 新字段.

Verify config layer extensions for MVP-3:
- outbox.auto_send_files defaults False, configurable via toml
- outbox.max_files_per_session defaults 3, configurable via toml
- mcp section + mcp.enabled defaults True, configurable via toml
- save→load round-trip preserves all knobs / save 后再 load 值不变
"""
from __future__ import annotations

import textwrap
from pathlib import Path

from feishu_happy import config as cfg_mod


def _write_toml(tmp_path: Path, body: str) -> Path:
    """Helper: write a config.toml under tmp_path / 写一个临时 config.toml."""
    p = tmp_path / "config.toml"
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


def test_load_outbox_defaults(tmp_path):
    """Only [feishu] in toml → file knobs default off, mcp default on.

    只有 [feishu] 时,文件回发默认 false,max=3,mcp 默认 true."""
    p = _write_toml(tmp_path, """
        [feishu]
        app_id = "cli_x"
        app_secret = "s"
    """)
    cfg = cfg_mod.load(p)
    assert cfg.outbox.auto_send_files is False
    assert cfg.outbox.max_files_per_session == 3
    assert cfg.mcp.enabled is True


def test_load_outbox_overrides(tmp_path):
    """[outbox] auto_send_files=true / max=1 / exclude_exts=[.tmp] all parsed.

    显式覆盖时,所有字段被正确解析."""
    p = _write_toml(tmp_path, """
        [feishu]
        app_id = "cli_x"
        app_secret = "s"

        [outbox]
        auto_send_files = true
        max_files_per_session = 1
        exclude_exts = [".tmp"]
    """)
    cfg = cfg_mod.load(p)
    assert cfg.outbox.auto_send_files is True
    assert cfg.outbox.max_files_per_session == 1
    assert cfg.outbox.exclude_exts == [".tmp"]


def test_load_mcp_disabled(tmp_path):
    """[mcp] enabled=false → cfg.mcp.enabled is False / 显式关闭 MCP."""
    p = _write_toml(tmp_path, """
        [feishu]
        app_id = "cli_x"
        app_secret = "s"

        [mcp]
        enabled = false
    """)
    cfg = cfg_mod.load(p)
    assert cfg.mcp.enabled is False


def test_save_roundtrip(tmp_path):
    """save(load(p)) → load → identical / 写出再读入,字段一致."""
    src = _write_toml(tmp_path, """
        [feishu]
        app_id = "cli_x"
        app_secret = "s"

        [outbox]
        auto_send_files = true
        max_files_per_session = 2
        exclude_exts = [".tmp", ".bak"]

        [mcp]
        enabled = false
    """)
    cfg1 = cfg_mod.load(src)
    out = tmp_path / "out.toml"
    cfg_mod.save(cfg1, out)
    cfg2 = cfg_mod.load(out)
    assert cfg2.outbox.auto_send_files is True
    assert cfg2.outbox.max_files_per_session == 2
    assert cfg2.outbox.exclude_exts == [".tmp", ".bak"]
    assert cfg2.mcp.enabled is False
