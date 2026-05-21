"""
Claude Code CLI 子进程管理。

每个用户维持一个会话（session），通过 --resume 复用上下文。
支持流式读取输出、中止任务、切换工作目录。
"""
import asyncio
import io
import json
import logging
import os
import tempfile
from pathlib import Path

from PIL import Image

log = logging.getLogger("feishu_happy.runner")

# ── 全局运行时设置（由 service.start() 在启动时从 config 注入）────────────────
# 这些变量在 import 时是占位值，service.py 启动后会用真实配置覆盖。
DEFAULT_CWD = str(Path.home())
ALLOWED_CWD_PREFIX = ""  # 空 = 不限制
CLAUDE_BIN = "claude"
MAX_TIMEOUT = 600

# MCP wiring (Task 10) — credentials & enable flag injected at service.start().
# Default disabled so test/CLI callers that build a runner without configure()
# never accidentally spawn claude with empty FEISHU_HAPPY_* env vars.
# MCP 注入相关:默认关闭,避免无凭据时误用空 env 启动 mcp_server.
APP_ID: str | None = None
APP_SECRET: str | None = None
MCP_ENABLED: bool = False

# Tool names exposed by feishu_happy.mcp_server. Pinned here so the
# --allowedTools value is single-sourced and easy to extend later.
# mcp_server 暴露的三个工具名,集中在此便于扩展.
_MCP_TOOL_NAMES: tuple[str, ...] = (
    "mcp__feishu-happy__feishu_send_file",
    "mcp__feishu-happy__feishu_send_image",
    "mcp__feishu-happy__feishu_list_inbox",
)


def configure(
    *,
    claude_bin: str,
    default_cwd: str,
    allowed_cwd_prefix: str,
    max_timeout: int,
    app_id: str | None = None,
    app_secret: str | None = None,
    mcp_enabled: bool | None = None,
) -> None:
    """由 service 启动时注入配置值；调一次就够。

    新增三个 MCP 相关参数都是可选,旧调用方不传也能继续工作:
      app_id / app_secret: 透传给子进程作为 FEISHU_HAPPY_APP_ID/SECRET
      mcp_enabled:        总开关,关闭后 run() 不写 mcp config / 不挂 --allowedTools
                          未显式传值时,只有 app_id/secret 都非空才启用,避免误启用.
    """
    global DEFAULT_CWD, ALLOWED_CWD_PREFIX, CLAUDE_BIN, MAX_TIMEOUT
    global APP_ID, APP_SECRET, MCP_ENABLED
    DEFAULT_CWD = default_cwd
    ALLOWED_CWD_PREFIX = allowed_cwd_prefix
    CLAUDE_BIN = claude_bin
    MAX_TIMEOUT = max_timeout
    APP_ID = app_id
    APP_SECRET = app_secret
    if mcp_enabled is None:
        # Auto-derive: only on when both creds are present.
        # 自动推断:凭据齐全才默认启用.
        MCP_ENABLED = bool(app_id and app_secret)
    else:
        MCP_ENABLED = bool(mcp_enabled)
    log.info(
        "runner configured: bin=%s default_cwd=%s allowed_prefix=%r max_timeout=%d mcp=%s",
        CLAUDE_BIN, DEFAULT_CWD, ALLOWED_CWD_PREFIX, MAX_TIMEOUT, MCP_ENABLED,
    )

# 工具图标映射
TOOL_ICONS = {
    "Bash": "💻",
    "Read": "📖",
    "Write": "✏️",
    "Edit": "✏️",
    "MultiEdit": "✏️",
    "Glob": "🔍",
    "Grep": "🔍",
    "Agent": "🤖",
    "WebFetch": "🌐",
    "WebSearch": "🌐",
    "TodoWrite": "📋",
}


def _tool_summary(name: str, input_dict: dict) -> str:
    """生成工具调用的简洁摘要（含图标）。"""
    icon = TOOL_ICONS.get(name, "🔧")
    if name == "Bash":
        cmd = input_dict.get("command", "").replace("\n", " ").strip()
        summary = cmd[:60] + "…" if len(cmd) > 60 else cmd
        return f"{icon} `{summary}`"
    elif name in ("Read", "Write", "Edit", "MultiEdit"):
        path = input_dict.get("file_path", input_dict.get("path", ""))
        return f"{icon} `{Path(path).name if path else '?'}`"
    elif name in ("Glob", "Grep"):
        pattern = input_dict.get("pattern", "")
        return f"{icon} `{pattern[:40]}`"
    elif name == "Agent":
        desc = input_dict.get("description", "subagent")
        return f"{icon} {desc[:40]}"
    else:
        return f"{icon} {name}"


def compress_image(image_bytes: bytes, max_side: int = 1568) -> bytes:
    """压缩图片到 max_side×max_side 以内，返回 JPEG bytes。"""
    img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
    w, h = img.size
    if max(w, h) > max_side:
        ratio = max_side / max(w, h)
        img = img.resize((int(w * ratio), int(h * ratio)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class ClaudeRunner:
    """管理 Claude Code CLI 子进程。无状态：cwd / session_id 每次 run() 传入。

    实例字段只保留 _process（用于 stop）。每个 Thread 持有一个独立 ClaudeRunner，
    所以不同话题并发 run 不会相互踩 _process。
    """

    def __init__(self):
        self._process: asyncio.subprocess.Process | None = None

    async def stop(self):
        """中止当前正在运行的 Claude 进程。"""
        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._process.kill()
            self._process = None
            return True
        return False

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    async def run(
        self,
        prompt: str,
        cwd: str,
        session_id: str | None = None,
        image_paths: list[str] | None = None,
        chat_id: str | None = None,
        on_chunk: callable = None,
        on_tool_start: callable = None,
        on_tool_result: callable = None,
        on_text: callable = None,
        on_thinking: callable = None,
    ) -> tuple[str, list[str], str | None]:
        """
        执行 Claude Code CLI，流式返回结果。

        参数：
          cwd:        本次运行的工作目录
          session_id: 如有则 --resume 复用上下文
          chat_id:    当前飞书会话 id;非空 + MCP_ENABLED 时挂载 feishu-happy MCP server

        返回 (最终文本, 工具调用日志, 新 session_id)。
        新 session_id 由调用方写回 Thread。
        """
        # 4.7 用 --effort 控制 thinking（adaptive 模式），不接受 --max-thinking-tokens
        # --include-partial-messages 启用 stream_event 增量事件
        cmd = [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--effort", "high",
               "--model", "claude-opus-4-7"]

        if session_id:
            cmd.extend(["--resume", session_id])

        # ── MCP wiring (Task 10) ──────────────────────────────────────────────
        # Only attach MCP if globally enabled AND we have a chat to scope to.
        # 仅在全局开启且有 chat 上下文时挂 MCP.临时文件路径放进 finally 清理.
        mcp_cfg_path: str | None = None
        spawn_env: dict[str, str] | None = None
        if MCP_ENABLED and chat_id and APP_ID and APP_SECRET:
            from feishu_happy import mcp_server  # late import: avoid cycle
            mcp_cfg = mcp_server.build_mcp_config_dict()
            fd, mcp_cfg_path = tempfile.mkstemp(
                prefix="feishu_happy_mcp_", suffix=".json",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(mcp_cfg, fh)
            except Exception:
                # If we couldn't write it, drop the file & fall through MCP-less.
                # 写入失败就清理临时文件、当作未开启 MCP.
                try:
                    os.unlink(mcp_cfg_path)
                except OSError:
                    pass
                mcp_cfg_path = None
            if mcp_cfg_path:
                cmd.extend(["--mcp-config", mcp_cfg_path,
                            "--allowedTools", ",".join(_MCP_TOOL_NAMES)])
                spawn_env = os.environ.copy()
                spawn_env["FEISHU_HAPPY_APP_ID"] = APP_ID
                spawn_env["FEISHU_HAPPY_APP_SECRET"] = APP_SECRET
                spawn_env["FEISHU_HAPPY_CHAT_ID"] = chat_id

        # 图片：告知 Claude 文件路径，由其 Read 工具读取（支持多模态）
        if image_paths:
            paths_str = "\n".join(f"- {p}" for p in image_paths)
            prompt = f"请先用 Read 工具读取以下图片文件，然后再回答：\n{paths_str}\n\n用户问题：{prompt}"

        cmd.append(prompt)

        log.info("执行: cwd=%s session=%s cmd=%s", cwd, session_id, " ".join(cmd[:6]) + "...")

        # limit=4MB：claude 的 system init 行包含所有 slash_commands，远超默认 64KB
        _limit = 4 * 1024 * 1024
        spawn_kwargs: dict = dict(
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            limit=_limit,
        )
        if spawn_env is not None:
            spawn_kwargs["env"] = spawn_env
        self._process = await asyncio.create_subprocess_exec(*cmd, **spawn_kwargs)

        accumulated: list[str] = []        # 所有 text block 增量累加
        thinking_buf: list[str] = []       # 当前 thinking block 增量累加（每块清零）
        tool_log: list[str] = []           # 已完成的工具调用（含图标）
        current_tool: str | None = None    # 当前进行中的工具
        result_text = ""
        new_session_id = None

        try:
            async def read_stream():
                nonlocal result_text, new_session_id, current_tool
                last_callback_len = 0

                while True:
                    line = await asyncio.wait_for(
                        self._process.stdout.readline(), timeout=MAX_TIMEOUT
                    )
                    if not line:
                        break
                    line = line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue

                    if event.get("session_id"):
                        new_session_id = event["session_id"]

                    # 流式增量：thinking / text 实时推送
                    if event.get("type") == "stream_event":
                        e = event.get("event", {})
                        et = e.get("type")
                        if et == "content_block_start":
                            cb = e.get("content_block", {})
                            if cb.get("type") == "thinking":
                                # 4.7 thinking 加密（redacted），只有 signature_delta 没明文，
                                # 给个占位让飞书进度卡能看到"思考中"
                                thinking_buf.clear()
                                if on_thinking:
                                    await on_thinking("（模型思考中…）")
                        elif et == "content_block_delta":
                            delta = e.get("delta", {})
                            dt = delta.get("type")
                            if dt == "text_delta":
                                t = delta.get("text", "")
                                if t:
                                    accumulated.append(t)
                                    if on_text:
                                        await on_text("".join(accumulated))
                            elif dt == "thinking_delta":
                                t = delta.get("thinking", "")
                                if t:
                                    thinking_buf.append(t)
                                    if on_thinking:
                                        await on_thinking("".join(thinking_buf))

                    # 完整 snapshot：仅取 tool_use（input 已完整），text/thinking 由 stream_event 处理避免重复
                    elif event.get("type") == "assistant":
                        msg = event.get("message", {})
                        for block in msg.get("content", []):
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "tool_use":
                                if current_tool:
                                    tool_log.append(f"✅ {current_tool}")
                                tool_id = block.get("id", "")
                                name = block.get("name", "?")
                                input_dict = block.get("input", {})
                                current_tool = _tool_summary(name, input_dict)
                                log.info("工具调用: %s", current_tool)
                                if on_tool_start:
                                    await on_tool_start(tool_id, name, input_dict)
                                elif on_chunk:
                                    await on_chunk(
                                        "".join(accumulated),
                                        list(tool_log),
                                        current_tool,
                                        True,
                                    )

                    elif event.get("type") == "user":
                        msg = event.get("message", {})
                        for block in msg.get("content", []):
                            if not isinstance(block, dict):
                                continue
                            if block.get("type") == "tool_result" and on_tool_result:
                                tool_use_id = block.get("tool_use_id", "")
                                raw = block.get("content", [])
                                if isinstance(raw, list):
                                    tr_text = "\n".join(
                                        c.get("text", "")
                                        for c in raw
                                        if isinstance(c, dict) and c.get("type") == "text"
                                    )
                                elif isinstance(raw, str):
                                    tr_text = raw
                                else:
                                    tr_text = ""
                                if tool_use_id:
                                    await on_tool_result(tool_use_id, tr_text)

                    if event.get("type") == "result":
                        result_text = event.get("result", "")

                    # 文本累积到 200 字时触发普通更新
                    current_text = "".join(accumulated)
                    if on_chunk and len(current_text) - last_callback_len >= 200:
                        last_callback_len = len(current_text)
                        await on_chunk(current_text, list(tool_log), current_tool, False)

            async def drain_stderr():
                err = await self._process.stderr.read()
                if err:
                    log.warning(
                        "claude stderr: %s",
                        err.decode("utf-8", errors="replace")[:500],
                    )

            await asyncio.gather(read_stream(), drain_stderr())
            await self._process.wait()

        except asyncio.TimeoutError:
            log.warning("Claude 执行超时，终止进程")
            await self.stop()
            result_text = "".join(accumulated) + "\n\n⚠️ 执行超时（10分钟），已中止。"

        finally:
            self._process = None
            # Drop the per-run MCP config tmpfile / 清理本次 run 的临时 mcp 配置
            if mcp_cfg_path:
                try:
                    os.unlink(mcp_cfg_path)
                except OSError:
                    pass

        # 最后一个工具完成
        if current_tool:
            tool_log.append(f"✅ {current_tool}")

        final = result_text or "".join(accumulated)
        return (final.strip() if final else "(无输出)"), tool_log, new_session_id


def save_temp_image(image_bytes: bytes) -> str:
    """将图片保存到临时文件，返回路径。"""
    fd, path = tempfile.mkstemp(suffix=".jpg", prefix="feishu_happy_")
    os.write(fd, image_bytes)
    os.close(fd)
    return path
