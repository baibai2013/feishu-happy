"""resume 失败自愈回归。

线上故障：常驻进程被 kill 前没把会话落盘 → 下次 --resume <sid> 时 claude 秒回
subtype=error_during_execution 的空 result + 一个全新的 ephemeral session_id。
旧代码直接采信这个新 id 存回 thread，于是每轮 resume 都失败、又存下另一个坏 id，
陷入死循环，用户永远看到「(无输出)」。

这里锁定修复：
  1. 首次 spawn 带 --resume 且 result.is_error → 丢弃坏 id，以全新会话(无 --resume)重试
  2. 重试成功的输出 + 干净 session_id 正常返回；坏 id 绝不回传(避免污染 thread)
  3. 覆盖 persistent 与 oneshot 两条路径
"""
import asyncio
import json
import pytest
from feishu_happy import claude_runner


def _line(obj) -> bytes:
    return (json.dumps(obj) + "\n").encode("utf-8")


def _err_result(sid: str) -> bytes:
    # 模拟 "No conversation found with session ID" → error_during_execution 空 result
    return _line({"type": "result", "subtype": "error_during_execution",
                  "is_error": True, "result": "", "session_id": sid})


def _ok_result(sid: str, text: str) -> bytes:
    return _line({"type": "result", "subtype": "success",
                  "is_error": False, "result": text, "session_id": sid})


class _ScriptedStdout:
    """按预设字节行逐行吐出，吐完返回 b'' (EOF)。"""
    def __init__(self, lines: list[bytes]):
        self._lines = list(lines)

    async def readline(self):
        if self._lines:
            return self._lines.pop(0)
        return b""

    async def read(self, *a):
        return b""


class _Stdin:
    def __init__(self):
        self.buf = b""
    def write(self, b): self.buf += b
    async def drain(self): pass
    def close(self): pass
    def is_closing(self): return False


class _ScriptedProc:
    def __init__(self, stdout_lines: list[bytes]):
        self.returncode = None            # 活着 → is_running True
        self.stdout = _ScriptedStdout(stdout_lines)
        self.stderr = _ScriptedStdout([])
        self.stdin = _Stdin()
    async def wait(self):
        self.returncode = 0
        return 0
    def terminate(self): self.returncode = 0
    def kill(self): self.returncode = -9


def _install_procs(monkeypatch, procs: list[_ScriptedProc]) -> dict:
    """让 create_subprocess_exec 依次返回 procs；记录每次的 cmd 到 captured['cmds']。"""
    captured = {"cmds": [], "procs": []}
    queue = list(procs)

    async def fake_create(*cmd, **kwargs):
        proc = queue.pop(0)
        captured["cmds"].append(list(cmd))
        captured["procs"].append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)
    return captured


@pytest.mark.asyncio
async def test_persistent_resume_failure_retries_fresh(monkeypatch, tmp_path):
    """常驻：带 --resume 首发 is_error → 无 --resume 重试 → 返回成功输出 + 干净 sid。"""
    procs = [
        _ScriptedProc([_err_result("ephemeral-dead-1")]),   # resume 失败
        _ScriptedProc([_ok_result("good-sid", "你好，我在")]),  # 全新会话成功
    ]
    captured = _install_procs(monkeypatch, procs)

    runner = claude_runner.ClaudeRunner()
    runner._persistent = True
    result, _tools, new_sid = await runner.run(
        "在吗", cwd=str(tmp_path), session_id="stale-sid-from-thread")

    assert result == "你好，我在"          # 不再是 "(无输出)"
    assert new_sid == "good-sid"           # 回传干净 id
    assert "ephemeral-dead-1" not in (new_sid or "")
    # 第一条命令带 --resume，第二条(重试)不带
    assert "--resume" in captured["cmds"][0]
    assert "--resume" not in captured["cmds"][1]
    assert runner.session_id == "good-sid"


@pytest.mark.asyncio
async def test_persistent_no_resume_no_retry(monkeypatch, tmp_path):
    """无 session_id(全新话题)时不应触发重试：单次 spawn 即可。"""
    procs = [_ScriptedProc([_ok_result("fresh", "ok")])]
    captured = _install_procs(monkeypatch, procs)

    runner = claude_runner.ClaudeRunner()
    runner._persistent = True
    result, _tools, new_sid = await runner.run("hi", cwd=str(tmp_path))

    assert result == "ok"
    assert new_sid == "fresh"
    assert len(captured["cmds"]) == 1     # 只 spawn 一次


@pytest.mark.asyncio
async def test_oneshot_resume_failure_retries_fresh(monkeypatch, tmp_path):
    """oneshot：同样在 resume 失败时无 --resume 重试。"""
    procs = [
        _ScriptedProc([_err_result("dead")]),
        _ScriptedProc([_ok_result("good2", "done")]),
    ]
    captured = _install_procs(monkeypatch, procs)

    runner = claude_runner.ClaudeRunner()
    runner._persistent = False
    result, _tools, new_sid = await runner.run(
        "继续", cwd=str(tmp_path), session_id="stale")

    assert result == "done"
    assert new_sid == "good2"
    assert "--resume" in captured["cmds"][0]
    assert "--resume" not in captured["cmds"][1]
