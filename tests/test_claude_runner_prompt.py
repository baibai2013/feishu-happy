"""run() 把 prompt 作为 JSON user message 写进 stdin（非位置参数）+ 多图注入格式回归。

新版 claude CLI 的 --allowedTools 是可变长参数，会贪婪吞掉位置参数 prompt，
所以 prompt 一律走 stdin（--input-format stream-json）。这里锁定:
  1. prompt 不出现在 argv 里（cmd 末尾不是 prompt）
  2. prompt 以 JSON user message 写入 stdin
  3. 多图注入格式: 每张图一行 - /path + 全角冒号「用户问题：」前缀
"""
import asyncio
import json
import pytest
from feishu_happy import claude_runner


class _FakeStream:
    """stdout/stderr stub: readline → b"", read → b""."""
    async def readline(self):
        return b""
    async def read(self, *args):
        return b""


class _FakeStdin:
    """记录写入字节的 stdin 桩。"""
    def __init__(self):
        self.buf = b""
    def write(self, b):
        self.buf += b
    async def drain(self):
        pass
    def close(self):
        pass
    def is_closing(self):
        return False


class _FakeProc:
    """最小可跑通 run() 的子进程桩。"""
    def __init__(self):
        self.returncode = 0
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
        self.stdin = _FakeStdin()
    async def wait(self):
        return 0
    def terminate(self):
        pass


def _stdin_prompt(proc: _FakeProc) -> str:
    """从写入 stdin 的 JSON user message 里取出 prompt 文本。"""
    line = proc.stdin.buf.decode("utf-8").strip()
    msg = json.loads(line)
    return msg["message"]["content"][0]["text"]


@pytest.mark.asyncio
async def test_multi_image_prompt(monkeypatch, tmp_path):
    """3 paths → stdin prompt 含 3 行 - /path + 全角冒号前缀。"""
    captured: dict = {}

    async def fake_create(*cmd, **kwargs):
        proc = _FakeProc()
        captured["cmd"] = list(cmd)
        captured["proc"] = proc
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    paths = [str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg"), str(tmp_path / "c.jpg")]
    runner = claude_runner.ClaudeRunner()
    runner._persistent = False  # 走 oneshot 路径（写完 stdin 即 close）
    await runner.run("分析这几张图", cwd=str(tmp_path), image_paths=paths)

    injected = _stdin_prompt(captured["proc"])
    for p in paths:
        assert f"- {p}" in injected
    assert "用户问题：分析这几张图" in injected
    # prompt 绝不能出现在 argv 里（否则 --allowedTools 会吞掉它）
    assert "分析这几张图" not in "".join(captured["cmd"])


@pytest.mark.asyncio
async def test_no_image_prompt_unchanged(monkeypatch, tmp_path):
    """无图时 stdin prompt 直接是原话，且 argv 末尾不是 prompt。"""
    captured: dict = {}

    async def fake_create(*cmd, **kwargs):
        proc = _FakeProc()
        captured["cmd"] = list(cmd)
        captured["proc"] = proc
        return proc
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    runner = claude_runner.ClaudeRunner()
    runner._persistent = False
    await runner.run("hi", cwd=str(tmp_path))

    assert _stdin_prompt(captured["proc"]) == "hi"
    assert captured["cmd"][-1] != "hi"
