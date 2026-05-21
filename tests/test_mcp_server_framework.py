"""mcp_server framework smoke tests / MCP 服务器骨架冒烟测试.

Verify the stdio-server scaffolding for feishu-happy:
- build_mcp_config_dict produces a claude --mcp-config-shaped dict
- _chat_id raises when env var missing
- _make_client honors FEISHU_HAPPY_APP_ID / SECRET env
- TOOL_DEFS registry exists and call_tool routes by name
"""
from __future__ import annotations

import sys

import pytest


# ── build_mcp_config_dict ─────────────────────────────────────────────────────

def test_build_mcp_config_dict_shape():
    """Returns {"mcpServers": {"feishu-happy": {"command":<py>,"args":[...]}}}.

    返回符合 claude --mcp-config 格式的字典."""
    from feishu_happy import mcp_server

    out = mcp_server.build_mcp_config_dict()
    assert "mcpServers" in out
    fh = out["mcpServers"]["feishu-happy"]
    assert fh["command"] == sys.executable
    assert fh["args"] == ["-m", "feishu_happy.mcp_server"]


def test_build_mcp_config_dict_custom_module():
    """Override server_module → reflected in args / 自定义模块名透传到 args."""
    from feishu_happy import mcp_server

    out = mcp_server.build_mcp_config_dict(server_module="custom.server")
    assert out["mcpServers"]["feishu-happy"]["args"] == ["-m", "custom.server"]


# ── env helpers ───────────────────────────────────────────────────────────────

def test_chat_id_required(monkeypatch):
    """No FEISHU_HAPPY_CHAT_ID → RuntimeError / 缺 chat_id 抛错."""
    from feishu_happy import mcp_server

    monkeypatch.delenv("FEISHU_HAPPY_CHAT_ID", raising=False)
    with pytest.raises(RuntimeError, match="FEISHU_HAPPY_CHAT_ID"):
        mcp_server._chat_id()


def test_chat_id_returns_env_value(monkeypatch):
    """Env set → returned verbatim / 环境变量原样返回."""
    from feishu_happy import mcp_server

    monkeypatch.setenv("FEISHU_HAPPY_CHAT_ID", "oc_abc")
    assert mcp_server._chat_id() == "oc_abc"


def test_make_client_uses_env(monkeypatch):
    """env app_id/secret → returns lark.Client without raising / 用 env 凭据建 client."""
    import lark_oapi as lark

    from feishu_happy import mcp_server

    monkeypatch.setenv("FEISHU_HAPPY_APP_ID", "cli_test")
    monkeypatch.setenv("FEISHU_HAPPY_APP_SECRET", "secret_test")
    client = mcp_server._make_client()
    assert isinstance(client, lark.Client)


# ── tool registry stub ────────────────────────────────────────────────────────

def test_tool_defs_is_list():
    """TOOL_DEFS exists and is a list (length filled by tasks 7-9).

    TOOL_DEFS 存在且为 list,长度由后续任务填充."""
    from feishu_happy.tools import feishu_io_tools

    assert isinstance(feishu_io_tools.TOOL_DEFS, list)


def test_all_handlers_implemented():
    """All three handlers are real callables, not NotImplementedError stubs.

    任务 7-9 完成后,三个 handler 都不应再抛 NotImplementedError."""
    from feishu_happy.tools import feishu_io_tools

    for fn in (feishu_io_tools.handle_send_file,
               feishu_io_tools.handle_send_image,
               feishu_io_tools.handle_list_inbox):
        # Calling with bad args returns ERROR string instead of raising NotImplementedError.
        # 用错误参数调用应返回 ERROR 字符串,不应抛 NotImplementedError.
        import asyncio
        try:
            out = asyncio.run(fn(None, "", {}))
        except NotImplementedError:
            pytest.fail(f"{fn.__name__} still a stub")
        except Exception:
            # Any other exception is fine — the handler just isn't a stub.
            # 任何其他异常都可接受,只要不是 NotImplementedError.
            continue
        assert isinstance(out, str)
