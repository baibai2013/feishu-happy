"""
Claude Code CLI 子进程管理。

默认「常驻进程」模式：每个 Thread 持有一个长连接 claude 进程，多轮对话
复用同一进程（省冷启）、stdin 持续喂 JSON user message，超时/异常自动重启
并用 --resume 恢复上下文。FEISHU_HAPPY_PERSISTENT=off 回退「每条消息 spawn 一次」。

prompt 一律走 stdin（--input-format stream-json），不用位置参数：新版 claude CLI
的 --allowedTools 是可变长参数，会贪婪吞掉后面的位置参数 prompt。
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

# 默认模型 / effort（闲聊场景调用方可覆盖为 sonnet / low）
DEFAULT_MODEL = "claude-opus-4-8"
DEFAULT_EFFORT = "high"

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


# ── stream-json 解析（公共逻辑，oneshot + 常驻进程都复用）─────────────────────

class StreamState:
    """单次任务的累积状态。常驻模式下每次 submit 创建一个新 state。"""
    __slots__ = ("accumulated", "thinking_buf", "tool_log", "current_tool",
                 "result_text", "new_session_id", "is_error")

    def __init__(self):
        self.accumulated: list[str] = []
        self.thinking_buf: list[str] = []
        self.tool_log: list[str] = []
        self.current_tool: str | None = None
        self.result_text: str = ""
        self.new_session_id: str | None = None
        # result 事件的 is_error；常见触发：--resume 的会话已不在磁盘上，claude 会
        # 秒回 subtype=error_during_execution 的空 result（见 _run_persistent 自愈）。
        self.is_error: bool = False


async def parse_stream_loop(
    stdout: asyncio.StreamReader,
    *,
    on_text=None, on_thinking=None,
    on_tool_start=None, on_tool_result=None, on_chunk=None,
    stop_on_result: bool = False,
    timeout: float = MAX_TIMEOUT,
) -> StreamState:
    """读 stream-json 事件，更新 state，调回调，返回最终 state。

    stop_on_result=False（默认 / oneshot）：读到 EOF 才停。
    stop_on_result=True（常驻模式）：读到 result 事件就 return，让进程继续等下个任务。
    """
    state = StreamState()
    last_callback_len = 0
    while True:
        try:
            line = await asyncio.wait_for(stdout.readline(), timeout=timeout)
        except ValueError as exc:
            # asyncio.StreamReader.readline 单行超 limit 会抛 ValueError
            # ("Separator is not found, and chunk exceed the limit")。
            # 不让整个 runner 死掉,改成跳过这一帧,继续读后面。
            log.warning("parse_stream_loop: 单行超 limit,跳过该事件 (%s)", exc)
            try:
                while True:
                    chunk = await asyncio.wait_for(stdout.read(65536), timeout=timeout)
                    if not chunk:
                        break
                    if b"\n" in chunk:
                        break
            except (asyncio.TimeoutError, ValueError):
                pass
            continue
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
            state.new_session_id = event["session_id"]

        etype = event.get("type")

        # 流式增量：thinking / text 实时推送
        if etype == "stream_event":
            e = event.get("event", {})
            et = e.get("type")
            if et == "content_block_start":
                cb = e.get("content_block", {})
                if cb.get("type") == "thinking":
                    # thinking 加密（redacted），只有 signature_delta 没明文，
                    # 给个占位让飞书进度卡能看到"思考中"
                    state.thinking_buf.clear()
                    if on_thinking:
                        await on_thinking("（模型思考中…）")
            elif et == "content_block_delta":
                delta = e.get("delta", {})
                dt = delta.get("type")
                if dt == "text_delta":
                    t = delta.get("text", "")
                    if t:
                        state.accumulated.append(t)
                        if on_text:
                            await on_text("".join(state.accumulated))
                elif dt == "thinking_delta":
                    t = delta.get("thinking", "")
                    if t:
                        state.thinking_buf.append(t)
                        if on_thinking:
                            await on_thinking("".join(state.thinking_buf))

        # 完整 snapshot：仅取 tool_use（input 已完整），text/thinking 由 stream_event 处理避免重复
        elif etype == "assistant":
            msg = event.get("message", {})
            for block in msg.get("content", []):
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use":
                    if state.current_tool:
                        state.tool_log.append(f"✅ {state.current_tool}")
                    tool_id = block.get("id", "")
                    name = block.get("name", "?")
                    input_dict = block.get("input", {})
                    state.current_tool = _tool_summary(name, input_dict)
                    log.info("工具调用: %s", state.current_tool)
                    if on_tool_start:
                        await on_tool_start(tool_id, name, input_dict)
                    elif on_chunk:
                        await on_chunk(
                            "".join(state.accumulated),
                            list(state.tool_log),
                            state.current_tool,
                            True,
                        )

        elif etype == "user":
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

        elif etype == "result":
            state.result_text = event.get("result", "")
            state.is_error = bool(event.get("is_error"))
            if stop_on_result:
                # 常驻模式：result 事件后退出循环，让进程继续等下个任务的 stdin
                if state.current_tool:
                    state.tool_log.append(f"✅ {state.current_tool}")
                    state.current_tool = None
                return state

        # 文本累积到 200 字时触发普通更新
        current_text = "".join(state.accumulated)
        if on_chunk and len(current_text) - last_callback_len >= 200:
            last_callback_len = len(current_text)
            await on_chunk(current_text, list(state.tool_log), state.current_tool, False)

    # 读到 EOF（oneshot 模式）：补提交最后一个 in-flight 工具
    if state.current_tool:
        state.tool_log.append(f"✅ {state.current_tool}")
        state.current_tool = None
    return state


class ClaudeRunner:
    """管理 Claude Code CLI 子进程。

    默认常驻：每个 Thread 持有一个独立 ClaudeRunner，进程在该 runner 生命周期内
    保活复用（同 thread 的 cwd/chat_id 固定）。不同话题 = 不同 runner = 不同进程，
    天然并行互不踩。FEISHU_HAPPY_PERSISTENT=off 回退每条消息 spawn 一次。
    """

    def __init__(self):
        self._process: asyncio.subprocess.Process | None = None
        self._submit_lock = asyncio.Lock()          # 同 runner 串行提交（常驻 stdin 单写者）
        self._spawn_sig: tuple | None = None         # (cwd,chat_id,mcp,model,effort) 变了要重启
        self._stderr_task: asyncio.Task | None = None
        self.session_id: str | None = None           # 常驻进程维持的会话(重启时 --resume 恢复)
        self._mcp_cfg_path: str | None = None         # 绑定到当前常驻进程的 mcp 临时文件
        # 默认常驻;FEISHU_HAPPY_PERSISTENT=off 回退「每条消息 spawn 一次」
        self._persistent = os.environ.get("FEISHU_HAPPY_PERSISTENT", "on").lower() \
            not in ("0", "off", "false", "no")

    async def stop(self):
        """中止当前 Claude 进程(常驻 / 一次性通用)，并清理 stderr task 与 mcp 临时文件。幂等。"""
        if self._stderr_task and not self._stderr_task.done():
            self._stderr_task.cancel()
        self._stderr_task = None
        self._spawn_sig = None
        # 删常驻进程绑定的 mcp 临时文件（进程已死才删，杜绝"文件没了但进程仍要用"）
        if self._mcp_cfg_path:
            try:
                os.unlink(self._mcp_cfg_path)
            except OSError:
                pass
            self._mcp_cfg_path = None
        if self._process and self._process.returncode is None:
            try:
                if self._process.stdin and not self._process.stdin.is_closing():
                    self._process.stdin.close()
            except Exception:
                pass
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._process.kill()
            self._process = None
            return True
        self._process = None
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
        model: str = DEFAULT_MODEL,
        effort: str = DEFAULT_EFFORT,
    ) -> tuple[str, list[str], str | None]:
        """
        执行 Claude Code CLI，流式返回结果。

        参数：
          cwd:        本次运行的工作目录
          session_id: 如有则 --resume 复用上下文
          chat_id:    当前飞书会话 id;非空 + MCP_ENABLED 时挂载 feishu-happy MCP server
          model:      claude --model（默认 opus-4-8；闲聊场景可传 sonnet）
          effort:     claude --effort（默认 high；闲聊场景可传 low）

        返回 (最终文本, 工具调用日志, 新 session_id)。
        新 session_id 由调用方写回 Thread。
        """
        prompt = self._format_prompt(prompt, image_paths)
        if self._persistent:
            return await self._run_persistent(
                prompt, cwd, session_id, chat_id,
                on_chunk=on_chunk, on_tool_start=on_tool_start,
                on_tool_result=on_tool_result, on_text=on_text, on_thinking=on_thinking,
                model=model, effort=effort,
            )
        return await self._run_oneshot(
            prompt, cwd, session_id, chat_id,
            on_chunk=on_chunk, on_tool_start=on_tool_start,
            on_tool_result=on_tool_result, on_text=on_text, on_thinking=on_thinking,
            model=model, effort=effort,
        )

    @staticmethod
    def _format_prompt(prompt: str, image_paths: list[str] | None) -> str:
        """图片：告知 Claude 文件路径，由其 Read 工具读取（支持多模态）。"""
        if image_paths:
            paths_str = "\n".join(f"- {p}" for p in image_paths)
            return (
                f"请先用 Read 工具读取以下图片文件，然后再回答：\n"
                f"{paths_str}\n\n用户问题：{prompt}"
            )
        return prompt

    @staticmethod
    def _build_mcp_injection(
        chat_id: str | None,
    ) -> tuple[list[str], dict[str, str] | None, str | None]:
        """构造 MCP 注入参数。职责单一：只建临时文件、绝不删（删由调用方按生命周期处理）。

        返回 (extra_cli_args, spawn_env, cfg_path)。
        不满足条件 / 写文件失败 → ([], None, None) 降级为无 MCP。
        """
        if not (MCP_ENABLED and chat_id and APP_ID and APP_SECRET):
            return [], None, None
        from feishu_happy import mcp_server  # late import: avoid cycle
        mcp_cfg = mcp_server.build_mcp_config_dict()
        fd, cfg_path = tempfile.mkstemp(prefix="feishu_happy_mcp_", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(mcp_cfg, fh)
        except Exception:
            try:
                os.unlink(cfg_path)
            except OSError:
                pass
            return [], None, None
        extra = ["--mcp-config", cfg_path, "--allowedTools", ",".join(_MCP_TOOL_NAMES)]
        spawn_env = os.environ.copy()
        spawn_env["FEISHU_HAPPY_APP_ID"] = APP_ID
        spawn_env["FEISHU_HAPPY_APP_SECRET"] = APP_SECRET
        spawn_env["FEISHU_HAPPY_CHAT_ID"] = chat_id
        return extra, spawn_env, cfg_path

    @staticmethod
    def _base_cmd(model: str, effort: str) -> list[str]:
        # --include-partial-messages 启用 stream_event 增量事件
        # --input-format stream-json：prompt 走 stdin 的 JSON user message（不用位置参数）
        return [CLAUDE_BIN, "-p", "--output-format", "stream-json", "--verbose",
                "--include-partial-messages", "--input-format", "stream-json",
                "--effort", effort, "--model", model]

    @staticmethod
    def _user_msg_bytes(prompt: str) -> bytes:
        msg = {"type": "user", "message": {"role": "user",
               "content": [{"type": "text", "text": prompt}]}}
        return (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")

    async def _drain_stderr_loop(self) -> None:
        """常驻进程的 stderr 持续读走，避免管道塞满阻塞。"""
        proc = self._process
        if not proc or not proc.stderr:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                txt = line.decode("utf-8", errors="replace").strip()
                if txt:
                    log.debug("claude stderr: %s", txt[:300])
        except (asyncio.CancelledError, Exception):
            pass

    async def _ensure_persistent_proc(
        self, cwd, chat_id, model, effort, resume_sid,
    ) -> None:
        """保证有一个匹配参数的常驻 claude 进程；参数变了或挂了就(重)spawn。"""
        # chat_id 入签名：MCP 的 FEISHU_HAPPY_CHAT_ID 经 env 在 spawn 时钉死，
        # 同 thread 内 chat_id 固定故正常永不重启，跨 chat 复用时才重启（防御性）。
        sig = (cwd, chat_id, MCP_ENABLED, model, effort)
        if self.is_running and self._spawn_sig == sig:
            return
        if self.is_running:
            await self.stop()   # 参数变 → 重启（stop 会删旧 mcp 文件）
        extra, spawn_env, cfg_path = self._build_mcp_injection(chat_id)
        self._mcp_cfg_path = cfg_path  # 绑定生命周期：进程死亡(stop)时才删
        cmd = self._base_cmd(model, effort)
        if resume_sid:
            cmd.extend(["--resume", resume_sid])
        cmd.extend(extra)
        log.info("常驻 spawn: cwd=%s chat=%s model=%s resume=%s mcp=%s",
                 cwd, chat_id or "-", model, resume_sid or "-", bool(cfg_path))
        # limit=4MB：claude system init 行含所有 slash_commands；配合 parse_stream_loop
        # 的 ValueError 跳行兜底，超大行也不会炸进程。
        spawn_kwargs: dict = dict(
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            limit=4 * 1024 * 1024,
        )
        if spawn_env is not None:
            spawn_kwargs["env"] = spawn_env
        self._process = await asyncio.create_subprocess_exec(*cmd, **spawn_kwargs)
        self._spawn_sig = sig
        self._stderr_task = asyncio.create_task(self._drain_stderr_loop())

    async def _submit_persistent(self, prompt, cwd, chat_id, model, effort,
                                 resume_sid, cb) -> StreamState:
        """(重)spawn 常驻进程 + 写 stdin + 读到 result。单次提交,不含重试/锁。"""
        await self._ensure_persistent_proc(cwd, chat_id, model, effort, resume_sid)
        self._process.stdin.write(self._user_msg_bytes(prompt))
        await self._process.stdin.drain()   # 不 close stdin（保活）
        return await parse_stream_loop(
            self._process.stdout, stop_on_result=True, timeout=MAX_TIMEOUT, **cb)

    async def _run_persistent(self, prompt, cwd, session_id=None, chat_id=None,
                              on_chunk=None, on_tool_start=None, on_tool_result=None,
                              on_text=None, on_thinking=None,
                              model=DEFAULT_MODEL, effort=DEFAULT_EFFORT):
        """常驻模式：prompt 走 stdin，读到 result 即返回，进程保活复用(省冷启)。

        resume 失败自愈：--resume 的会话若已不在磁盘上(进程被 kill 前没落盘),claude 会
        秒回一个 is_error 的空 result + 全新 session_id。若直接采信这个新 id,会陷入
        「每轮 resume 都失败 → 又存下一个坏 id」的死循环(表现为永远 (无输出))。这里检测到
        resume 失败就丢弃坏 id、以全新会话重试一次,保证用户总能拿到回复。
        """
        cb = dict(on_text=on_text, on_thinking=on_thinking, on_tool_start=on_tool_start,
                  on_tool_result=on_tool_result, on_chunk=on_chunk)
        async with self._submit_lock:
            # 进程没起/挂了 → 用最近会话 id 恢复(优先 self.session_id,其次调用方传入)
            resume_sid = (self.session_id or session_id) if not self.is_running else None
            try:
                state = await self._submit_persistent(
                    prompt, cwd, chat_id, model, effort, resume_sid, cb)
                if state.is_error and resume_sid:
                    log.warning("resume 失败(sid=%s 已失效),丢弃并以全新会话重试", resume_sid)
                    self.session_id = None
                    await self.stop()  # 杀掉已 error 退出的进程,确保下次重新 spawn
                    state = await self._submit_persistent(
                        prompt, cwd, chat_id, model, effort, None, cb)
            except asyncio.TimeoutError:
                log.warning("常驻执行超时,重启进程")
                await self.stop()
                return "⚠️ 执行超时（10分钟），已中止。", [], None
            except Exception as exc:
                log.warning("常驻进程异常(%s),已重启,请重发", type(exc).__name__)
                await self.stop()
                return (f"⚠️ 进程异常（{type(exc).__name__}），已重启，请重发消息。",
                        [], None)
            # 只有成功的 result 才更新/回传会话 id,杜绝把坏 id 落盘
            if not state.is_error and state.new_session_id:
                self.session_id = state.new_session_id
            final = state.result_text or "".join(state.accumulated)
            if state.is_error and not final:
                final = "⚠️ 执行出错（已重置会话），请重试。"
            ret_sid = self.session_id if not state.is_error else None
            return (final.strip() if final else "(无输出)"), state.tool_log, ret_sid

    async def _submit_oneshot(self, prompt, cwd, chat_id, model, effort,
                              resume_sid, cb) -> StreamState:
        """单次 spawn → 写 stdin(close=EOF) → 读到 EOF。含 stderr 排空 + cfg 清理。

        prompt 走 stdin 的 JSON user message：绝不用位置参数，否则带 MCP 时
        --allowedTools 会贪婪吞掉 prompt（报 "Input must be provided"）。
        """
        extra, spawn_env, cfg_path = self._build_mcp_injection(chat_id)
        cmd = self._base_cmd(model, effort)
        if resume_sid:
            cmd.extend(["--resume", resume_sid])
        cmd.extend(extra)
        log.info("执行(oneshot): cwd=%s session=%s mcp=%s prompt_len=%d",
                 cwd, resume_sid, bool(cfg_path), len(prompt))
        spawn_kwargs: dict = dict(
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            limit=4 * 1024 * 1024,
        )
        if spawn_env is not None:
            spawn_kwargs["env"] = spawn_env
        self._process = await asyncio.create_subprocess_exec(*cmd, **spawn_kwargs)

        # 写 prompt 到 stdin 后 close → EOF 让进程处理完退出
        if self._process.stdin is not None:
            self._process.stdin.write(self._user_msg_bytes(prompt))
            await self._process.stdin.drain()
            self._process.stdin.close()

        state = StreamState()
        try:
            async def _read():
                nonlocal state
                state = await parse_stream_loop(
                    self._process.stdout, stop_on_result=False,
                    timeout=MAX_TIMEOUT, **cb)

            async def _drain_stderr():
                err = await self._process.stderr.read()
                if err:
                    log.warning("claude stderr: %s",
                                err.decode("utf-8", errors="replace")[:500])

            await asyncio.gather(_read(), _drain_stderr())
            await self._process.wait()
        except asyncio.TimeoutError:
            log.warning("Claude 执行超时，终止进程")
            await self.stop()
            state.result_text = "".join(state.accumulated) + "\n\n⚠️ 执行超时（10分钟），已中止。"
        finally:
            self._process = None
            if cfg_path:
                try:
                    os.unlink(cfg_path)
                except OSError:
                    pass
        return state

    async def _run_oneshot(self, prompt, cwd, session_id=None, chat_id=None,
                           on_chunk=None, on_tool_start=None, on_tool_result=None,
                           on_text=None, on_thinking=None,
                           model=DEFAULT_MODEL, effort=DEFAULT_EFFORT):
        """每条消息 spawn 一次 + --resume（FEISHU_HAPPY_PERSISTENT=off 兜底）。

        与常驻模式一样做 resume 失败自愈：坏 session id 会让 claude 秒回空 result,
        检测到 is_error 就丢弃并以全新会话重试一次（详见 _run_persistent）。
        """
        cb = dict(on_text=on_text, on_thinking=on_thinking, on_tool_start=on_tool_start,
                  on_tool_result=on_tool_result, on_chunk=on_chunk)
        state = await self._submit_oneshot(
            prompt, cwd, chat_id, model, effort, session_id, cb)
        if state.is_error and session_id:
            log.warning("oneshot resume 失败(sid=%s 已失效),以全新会话重试", session_id)
            state = await self._submit_oneshot(
                prompt, cwd, chat_id, model, effort, None, cb)
        final = state.result_text or "".join(state.accumulated)
        if state.is_error and not final:
            final = "⚠️ 执行出错（已重置会话），请重试。"
        ret_sid = state.new_session_id if not state.is_error else None
        return (final.strip() if final else "(无输出)"), state.tool_log, ret_sid


def save_temp_image(image_bytes: bytes) -> str:
    """将图片保存到临时文件，返回路径。"""
    fd, path = tempfile.mkstemp(suffix=".jpg", prefix="feishu_happy_")
    os.write(fd, image_bytes)
    os.close(fd)
    return path
