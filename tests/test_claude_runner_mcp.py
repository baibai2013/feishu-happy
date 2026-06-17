"""claude_runner --mcp-config + env injection / claude_runner MCP 配置与环境注入测试.

Pin the claude subprocess spawn so it carries:
- --mcp-config <tmpfile> with build_mcp_config_dict() contents
- --allowedTools listing the 3 mcp__feishu-happy__* tool names
- env containing FEISHU_HAPPY_APP_ID / SECRET / CHAT_ID
- tmpfile cleaned up after run() returns
锁定 claude_runner 在 run() 时,会写一个临时 mcp config 文件、传 --mcp-config、
注入凭据 env、注册 allowedTools,且 run 结束后清理临时文件.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

from feishu_happy import claude_runner


# ── shared subprocess stub / 共享子进程桩 ─────────────────────────────────────


class _FakeStream:
    """stdout/stderr stub so the read loop exits immediately.

    stdout/stderr 桩,readline/read 立刻返回空 bytes 让 run() 干脆退出."""
    async def readline(self):
        return b""

    async def read(self):
        return b""


class _FakeProc:
    """Minimal asyncio subprocess stub / 最小 asyncio 子进程桩."""
    def __init__(self):
        self.returncode = 0
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()

    async def wait(self):
        return 0

    def terminate(self):
        pass


def _capture_spawn(monkeypatch) -> dict:
    """Patch create_subprocess_exec to capture cmd/env, then return _FakeProc.

    截获 cmd 与 kwargs(含 env),便于断言 spawn 形态."""
    captured: dict = {}

    async def fake_create(*cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = dict(kwargs)
        # Snapshot whether the mcp config tmpfile exists at spawn time.
        # 记录 spawn 当下 mcp config 临时文件是否仍在.
        for i, a in enumerate(cmd):
            if a == "--mcp-config" and i + 1 < len(cmd):
                p = Path(cmd[i + 1])
                captured["mcp_path_at_spawn"] = str(p)
                captured["mcp_exists_at_spawn"] = p.exists()
                if p.exists():
                    captured["mcp_payload"] = json.loads(p.read_text())
                break
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    return captured


# ── default behavior: no chat_id / no MCP ─────────────────────────────────────


@pytest.mark.asyncio
async def test_run_without_chat_id_omits_mcp_config(monkeypatch, tmp_path):
    """No chat_id → no --mcp-config flag, no FEISHU_HAPPY_* env.

    不传 chat_id 时,cmd 不含 --mcp-config,env 不含 FEISHU_HAPPY_*."""
    captured = _capture_spawn(monkeypatch)
    # Reset module globals to defaults / 复位模块级全局
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
        app_id="cli_xxx",
        app_secret="sec_xxx",
        mcp_enabled=True,
    )

    runner = claude_runner.ClaudeRunner()
    await runner.run("hello", cwd=str(tmp_path))

    cmd = captured["cmd"]
    assert "--mcp-config" not in cmd
    env = captured["kwargs"].get("env")
    if env is not None:
        # If env was passed, still must NOT contain FEISHU_HAPPY_CHAT_ID.
        # 即便传了 env,也不应携带 chat_id(因为没有上下文)。
        assert "FEISHU_HAPPY_CHAT_ID" not in env


@pytest.mark.asyncio
async def test_run_mcp_disabled_omits_mcp_config(monkeypatch, tmp_path):
    """mcp_enabled=False → no --mcp-config even with chat_id.

    mcp_enabled=False 时,即使有 chat_id 也不挂 mcp config."""
    captured = _capture_spawn(monkeypatch)
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
        app_id="cli_xxx",
        app_secret="sec_xxx",
        mcp_enabled=False,
    )

    runner = claude_runner.ClaudeRunner()
    await runner.run("hi", cwd=str(tmp_path), chat_id="oc_test")

    cmd = captured["cmd"]
    assert "--mcp-config" not in cmd


# ── happy path: chat_id + mcp_enabled=True ────────────────────────────────────


@pytest.mark.asyncio
async def test_run_with_chat_id_adds_mcp_config_flag(monkeypatch, tmp_path):
    """chat_id + mcp_enabled → --mcp-config <tmpfile> in cmd, content matches builder.

    有 chat_id 且开启 mcp 时,cmd 含 --mcp-config,临时文件内容 == build_mcp_config_dict()."""
    captured = _capture_spawn(monkeypatch)
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
        app_id="cli_xxx",
        app_secret="sec_xxx",
        mcp_enabled=True,
    )

    runner = claude_runner.ClaudeRunner()
    await runner.run("hi", cwd=str(tmp_path), chat_id="oc_test")

    cmd = captured["cmd"]
    assert "--mcp-config" in cmd
    idx = cmd.index("--mcp-config")
    cfg_path = cmd[idx + 1]
    assert isinstance(cfg_path, str) and cfg_path
    assert captured["mcp_exists_at_spawn"] is True

    # Content shape pinned by mcp_server.build_mcp_config_dict
    # 内容形态与 build_mcp_config_dict 一致
    from feishu_happy import mcp_server
    assert captured["mcp_payload"] == mcp_server.build_mcp_config_dict()


@pytest.mark.asyncio
async def test_run_with_chat_id_injects_env(monkeypatch, tmp_path):
    """env passed to subprocess carries FEISHU_HAPPY_APP_ID/SECRET/CHAT_ID.

    env 必须包含三个 FEISHU_HAPPY_* 变量,供 mcp_server 读取."""
    captured = _capture_spawn(monkeypatch)
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
        app_id="cli_abc",
        app_secret="sec_abc",
        mcp_enabled=True,
    )

    runner = claude_runner.ClaudeRunner()
    await runner.run("hi", cwd=str(tmp_path), chat_id="oc_chat_42")

    env = captured["kwargs"].get("env")
    assert env is not None, "env= must be passed when MCP is on"
    assert env["FEISHU_HAPPY_APP_ID"] == "cli_abc"
    assert env["FEISHU_HAPPY_APP_SECRET"] == "sec_abc"
    assert env["FEISHU_HAPPY_CHAT_ID"] == "oc_chat_42"
    # Parent env must still be inherited (PATH at minimum) so claude can spawn.
    # 父进程 env 必须继承,否则 claude 无 PATH 等基础变量.
    assert "PATH" in env


@pytest.mark.asyncio
async def test_run_with_chat_id_lists_allowed_tools(monkeypatch, tmp_path):
    """cmd contains --allowedTools enumerating the three feishu-happy MCP tools.

    cmd 含 --allowedTools,枚举 send_file/send_image/list_inbox 三个 mcp 工具."""
    captured = _capture_spawn(monkeypatch)
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
        app_id="cli_xxx",
        app_secret="sec_xxx",
        mcp_enabled=True,
    )

    runner = claude_runner.ClaudeRunner()
    await runner.run("hi", cwd=str(tmp_path), chat_id="oc_test")

    cmd = captured["cmd"]
    assert "--allowedTools" in cmd
    val = cmd[cmd.index("--allowedTools") + 1]
    assert "mcp__feishu-happy__feishu_send_file" in val
    assert "mcp__feishu-happy__feishu_send_image" in val
    assert "mcp__feishu-happy__feishu_list_inbox" in val


@pytest.mark.asyncio
async def test_run_cleans_up_mcp_config_tmpfile(monkeypatch, tmp_path):
    """After run() returns, the tmpfile is deleted.

    run() 退出后,临时 mcp config 文件已被清理."""
    captured = _capture_spawn(monkeypatch)
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
        app_id="cli_xxx",
        app_secret="sec_xxx",
        mcp_enabled=True,
    )

    runner = claude_runner.ClaudeRunner()
    await runner.run("hi", cwd=str(tmp_path), chat_id="oc_test")

    cfg_path = captured["mcp_path_at_spawn"]
    assert not os.path.exists(cfg_path), \
        f"tmpfile {cfg_path} should be cleaned up after run()"


# ── configure() defaults guard ────────────────────────────────────────────────


def test_configure_defaults_keep_existing_callers_working(monkeypatch, tmp_path):
    """configure() still accepts old signature (no app_id/secret/mcp_enabled).

    旧调用方(只传 4 个 kwargs)仍能 configure 不报错,默认 mcp_enabled 关闭以防误启用."""
    # Should not raise / 不应抛错
    claude_runner.configure(
        claude_bin="claude",
        default_cwd=str(tmp_path),
        allowed_cwd_prefix="",
        max_timeout=600,
    )
    # Default should leave MCP disabled when no creds were provided
    # 没传凭据时,默认应关闭 MCP,避免误把 None 凭据塞进 env.
    assert claude_runner.MCP_ENABLED is False or claude_runner.APP_ID in (None, "")
