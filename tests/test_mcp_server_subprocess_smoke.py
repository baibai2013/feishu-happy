"""End-to-end MCP server boot smoke / MCP server 子进程冒烟启动测试.

What this guards:
- `python -m feishu_happy.mcp_server` (the exact command in build_mcp_config_dict)
  imports cleanly without env vars or auth.
- The stdio_server loop respects EOF on stdin and exits without hanging.
- list_tools() is wired and returns the 3-tool registry.

How:
- Spawn the module as a subprocess.
- Send one JSON-RPC initialize + tools/list request via stdin.
- Close stdin so the server exits.
- Parse stdout, expect at least the 3 tool names back.

Why automate this part of "manual e2e":
- Catches packaging regressions (renamed module, missing __main__) cheaply.
- Real Feishu send is still manual (see doc/plans/2026-05-21-mvp-3-smoke.md);
  this just pins the bridge between claude_runner and mcp_server.

冒烟启动测试:确认 `python -m feishu_happy.mcp_server` 能起、stdio 协议响应
list_tools、收到 EOF 后正常退出.真飞书发送仍需人工冒烟,本测试只锁打包 / 协议层.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest


_REPO_ROOT = Path(__file__).resolve().parent.parent


def _rpc(idx: int, method: str, params: dict | None = None) -> bytes:
    """One JSON-RPC line with a trailing \\n / 单行 JSON-RPC 请求."""
    body: dict = {"jsonrpc": "2.0", "id": idx, "method": method}
    if params is not None:
        body["params"] = params
    return (json.dumps(body) + "\n").encode("utf-8")


@pytest.mark.asyncio
async def test_mcp_server_lists_three_tools_over_stdio():
    """Spawn the module, do initialize + tools/list, see 3 tool names back.

    起子进程,完成 initialize 与 tools/list,断言三个工具名都回来了."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "feishu_happy.mcp_server",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(_REPO_ROOT),
    )

    # Minimum MCP handshake: initialize → initialized → tools/list.
    # 最小握手:initialize → notifications/initialized → tools/list.
    proc.stdin.write(_rpc(1, "initialize", {
        "protocolVersion": "2024-11-05",
        "capabilities": {},
        "clientInfo": {"name": "smoke", "version": "0"},
    }))
    proc.stdin.write(
        (json.dumps({"jsonrpc": "2.0",
                     "method": "notifications/initialized"}) + "\n").encode()
    )
    proc.stdin.write(_rpc(2, "tools/list"))
    await proc.stdin.drain()
    proc.stdin.close()

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=15)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        pytest.fail("mcp_server did not exit after stdin close")

    # Walk every JSON line on stdout, find the tools/list response (id=2).
    # 扫 stdout 每行 JSON,找 id=2 的 tools/list 响应.
    tool_names: set[str] = set()
    for line in stdout.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        if evt.get("id") == 2 and "result" in evt:
            for t in evt["result"].get("tools", []):
                tool_names.add(t.get("name", ""))

    assert {"feishu_send_file", "feishu_send_image",
            "feishu_list_inbox"} <= tool_names, (
        f"missing tools, saw: {tool_names!r}, "
        f"stderr: {stderr.decode('utf-8', errors='replace')[:400]}"
    )
    assert proc.returncode == 0, (
        f"unexpected exit code {proc.returncode}; "
        f"stderr: {stderr.decode('utf-8', errors='replace')[:400]}"
    )
