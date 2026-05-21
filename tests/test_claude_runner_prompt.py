"""run() injects multi-image paths in the same single-line list / 多图 prompt 注入格式回归."""
# Pin claude_runner.run prompt format: each image becomes a "- /path" line + question prefix
# 锁定 claude_runner.run 的 prompt 注入格式: 每张图一行 - /path,前缀加用户问题
import asyncio
import pytest
from feishu_happy import claude_runner


class _FakeStream:
    """stdout/stderr stub: readline → b"", read → b""."""
    async def readline(self):
        # Empty bytes ends the read loop / 空 bytes 让 readline 循环退出
        return b""
    async def read(self):
        return b""


class _FakeProc:
    """Minimal asyncio subprocess stub for run() to complete cleanly.
    最小可跑通 run() 的子进程桩."""
    def __init__(self):
        self.returncode = 0
        self.stdout = _FakeStream()
        self.stderr = _FakeStream()
    async def wait(self):
        return 0
    def terminate(self):
        pass


@pytest.mark.asyncio
async def test_multi_image_prompt(monkeypatch, tmp_path):
    """3 paths → prompt 含 3 行 - /path / 3 张图 prompt 出现 3 行 - /path."""
    captured: dict = {}
    async def fake_create(*cmd, **kwargs):
        # The last argv is the constructed prompt / 最后一个 argv 就是 prompt
        captured["cmd"] = list(cmd)
        return _FakeProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    paths = [str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg"), str(tmp_path / "c.jpg")]
    runner = claude_runner.ClaudeRunner()
    await runner.run("分析这几张图", cwd=str(tmp_path), image_paths=paths)

    injected = captured["cmd"][-1]
    for p in paths:
        assert f"- {p}" in injected
    # full-width colon as in claude_runner.py:153 / 注入文案使用全角冒号
    assert "用户问题：分析这几张图" in injected


@pytest.mark.asyncio
async def test_no_image_prompt_unchanged(monkeypatch, tmp_path):
    """No images: prompt is the raw user text / 无图时 prompt 直接是原话."""
    captured: dict = {}
    async def fake_create(*cmd, **kwargs):
        captured["cmd"] = list(cmd)
        return _FakeProc()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

    runner = claude_runner.ClaudeRunner()
    await runner.run("hi", cwd=str(tmp_path))
    assert captured["cmd"][-1] == "hi"
