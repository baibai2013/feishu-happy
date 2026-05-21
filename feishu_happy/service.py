"""
feishu-happy 守护进程主循环。

通过 `feishu_happy.cli` 启动，cli 调用 start(config) 进入这里。
原 cc_bridge.main 重命名而来，凭证/cwd 从 config 注入。
"""
import asyncio
import base64
import json
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

import lark_oapi as lark
from lark_oapi.api.im.v1.model.p2_im_message_receive_v1 import P2ImMessageReceiveV1

from feishu_happy import claude_runner, inbox_store, thread_router
from feishu_happy.config import Config
from feishu_happy.message_handler import handle_message, set_allowed_users, set_outbox_config
from feishu_happy.feishu_sdk import download_image, reply_rich_card, send_rich_card

log = logging.getLogger("feishu_happy.service")

# ── 单实例锁（PID 文件） ───────────────────────────────────────────────────────
_PID_FILE = Path.home() / ".feishu-happy" / "service.pid"


def _acquire_singleton() -> None:
    """检测并杀掉已有实例，然后写入当前 PID。"""
    _PID_FILE.parent.mkdir(parents=True, exist_ok=True)
    if _PID_FILE.exists():
        try:
            old_pid = int(_PID_FILE.read_text().strip())
            if old_pid != os.getpid():
                os.kill(old_pid, signal.SIGTERM)
                log.warning("已终止旧实例 PID=%d", old_pid)
        except (ValueError, ProcessLookupError):
            pass
    _PID_FILE.write_text(str(os.getpid()))


def _release_singleton() -> None:
    try:
        _PID_FILE.unlink()
    except FileNotFoundError:
        pass


# ── 运行时填充（start() 注入）────────────────────────────────────────────────
APP_ID: str = ""
APP_SECRET: str = ""
BOT_OPEN_ID: str = os.getenv("FEISHU_HAPPY_BOT_OPEN_ID", "")

# ── 待处理图片（等用户补充问题）────────────────────────────────────────────────
# key 用 (chat_id, sender_id)：群里每个人独立缓存，避免互相串图
# value 升级为 list[bytes] 支持多图；_pending_images_at 记录写入时间用于 TTL/LRU
_pending_images: dict[tuple[str, str], list[bytes]] = {}
_pending_images_at: dict[tuple[str, str], float] = {}
_PENDING_TTL = 300        # 5 min
_PENDING_MAX = 200        # LRU cap
_MAX_IMAGES_PER_MSG = 6   # Claude 多模态请求上限,溢出截断 + 提示卡


def _pending_put(key: tuple[str, str], chunk: bytes) -> None:
    """Append a new image bytes for `key`, refresh ts / 追加一张图并刷新时间戳."""
    _pending_images.setdefault(key, []).append(chunk)
    _pending_images_at[key] = time.time()


def _pending_pop(key: tuple[str, str]) -> list[bytes]:
    """Pop everything pending under `key` / 取走该 key 下全部图片."""
    _pending_images_at.pop(key, None)
    return _pending_images.pop(key, [])


def _cleanup_pending() -> None:
    """Drop expired entries; if still over cap evict oldest by ts / 清过期 + LRU 淘汰."""
    now = time.time()
    expired = [k for k, t in _pending_images_at.items() if now - t > _PENDING_TTL]
    for k in expired:
        _pending_images.pop(k, None)
        _pending_images_at.pop(k, None)
    if len(_pending_images_at) > _PENDING_MAX:
        # sort by ts asc, drop oldest until under cap
        for k, _ in sorted(_pending_images_at.items(), key=lambda kv: kv[1])[
            : len(_pending_images_at) - _PENDING_MAX
        ]:
            _pending_images.pop(k, None)
            _pending_images_at.pop(k, None)

# ── 去重 ─────────────────────────────────────────────────────────────────────
_processed: set[str] = set()
_MAX_PROCESSED = 500


def _dedup(message_id: str) -> bool:
    """返回 True 表示已处理过，应跳过。"""
    if message_id in _processed:
        return True
    _processed.add(message_id)
    if len(_processed) > _MAX_PROCESSED:
        # 简单清理：保留最近一半
        to_remove = list(_processed)[:_MAX_PROCESSED // 2]
        for mid in to_remove:
            _processed.discard(mid)
    return False


# ── 飞书客户端 ───────────────────────────────────────────────────────────────
# 延迟初始化：start() 注入凭证后才能 build；否则构造出来的 client 会用空凭证
_client: lark.Client | None = None
_gc_task = None  # concurrent.futures.Future from run_coroutine_threadsafe / 后台 GC handle


def _make_client() -> lark.Client:
    return (
        lark.Client.builder()
        .app_id(APP_ID)
        .app_secret(APP_SECRET)
        .log_level(lark.LogLevel.WARNING)
        .build()
    )

# ── asyncio 事件循环（在独立线程运行）───────────────────────────────────────
_loop: asyncio.AbstractEventLoop | None = None


def _get_loop() -> asyncio.AbstractEventLoop:
    global _loop
    if _loop is None or _loop.is_closed():
        _loop = asyncio.new_event_loop()
        t = threading.Thread(target=_loop.run_forever, daemon=True)
        t.start()
    return _loop


# ── 引用上下文提取 ────────────────────────────────────────────────────────────

def _extract_card_text(content) -> str:
    """从 interactive 卡片 JSON 中提取文字。

    兼容：
    - API 简化格式：{"title": "...", "elements": [[{"tag":"text","text":"..."}, ...], ...]}
    - v1 卡片：{"header":..., "elements": [{"tag":"div","text":{"tag":"lark_md","content":"..."}}]}
    - v2 卡片：{"schema":"2.0", "header":..., "body": {"elements": [{"tag":"markdown","content":"..."}, {"tag":"code_block","language":"...","text":"..."}]}}
    """
    parts: list[str] = []
    if isinstance(content, dict):
        title = content.get("header", {}).get("title", {}).get("content", "") \
            or content.get("title", "")
        if title:
            parts.append(f"**{title}**")
        # v2 schema：elements 在 body 里
        elements = content.get("body", {}).get("elements") or content.get("elements", [])
    elif isinstance(content, list):
        elements = content
    else:
        return ""
    for elem in elements:
        if isinstance(elem, list):
            # API 简化格式：一段是 list，元素 {tag:text,text:""}
            line_parts = []
            for sub in elem:
                if not isinstance(sub, dict):
                    continue
                tag = sub.get("tag")
                if tag == "text":
                    line_parts.append(sub.get("text", ""))
                elif tag == "a":
                    line_parts.append(sub.get("text", "") or sub.get("href", ""))
            if line_parts:
                parts.append("".join(line_parts))
            continue
        if not isinstance(elem, dict):
            continue
        tag = elem.get("tag")
        if tag == "div":
            t = elem.get("text", {})
            if isinstance(t, dict) and t.get("tag") == "lark_md":
                c = t.get("content", "")
                if c:
                    parts.append(c)
        elif tag == "markdown":
            c = elem.get("content", "")
            if c:
                parts.append(c)
        elif tag == "code_block":
            lang = (elem.get("language") or "").lower()
            text = elem.get("text", "")
            if text:
                parts.append(f"```{lang}\n{text}\n```")
    return "\n".join(parts)[:2000]


def _collect_post(client, message_id: str, content: dict) -> tuple[list[str], list[bytes], list[str], list[dict]]:
    """Walk a post message body and return (texts, image_bytes_list, quote_parts, file_metas).

    飞书 post.content 是 paragraphs[paragraphs[element]] 的二维结构.
    img/quote 都按出现顺序枚举,不再"只挑第一张"——MVP-1 §4.2.1 多图支持.
    file 元素(MVP-2 §Task 7)按出现顺序拆出 file_meta dict,交给 _ingest_metas 落盘.
    """
    texts: list[str] = []
    imgs: list[bytes] = []
    quotes: list[str] = []
    file_metas: list[dict] = []
    for para in (content.get("content") or []):
        for elem in para:
            if not isinstance(elem, dict):
                continue
            tag = elem.get("tag")
            if tag == "text":
                texts.append(elem.get("text", ""))
            elif tag == "img":
                image_key = elem.get("image_key", "")
                if image_key:
                    b64, _ = download_image(client, message_id, image_key)
                    if b64:
                        imgs.append(base64.b64decode(b64))
            elif tag == "quote":
                q = elem.get("content", "") or elem.get("text", "")
                if not q and isinstance(elem.get("elements"), list):
                    q = "".join(
                        e.get("text", "") for e in elem["elements"]
                        if isinstance(e, dict) and e.get("tag") == "text"
                    )
                if q:
                    quotes.append(str(q).strip())
            elif tag == "file":
                file_metas.append({
                    "file_key": elem.get("file_key", ""),
                    "file_name": elem.get("file_name", "") or "unnamed",
                    "file_size": elem.get("file_size", 0),
                })
    return texts, imgs, quotes, file_metas


def _fetch_parent_payload(parent_id: str) -> tuple[str, list[bytes]]:
    """Return (text, image_bytes_list) for a parent message.

    image / post-with-img / interactive 三种都归一到 (text, imgs):
    - text:        (content.text, [])
    - image:       ("", [bytes])
    - post:        (text 拼接, [imgs..])
    - interactive: (cached or 提取文本, [])  # 卡片正文优先走本地缓存
    """
    if not parent_id:
        return "", []
    from feishu_happy.message_handler import lookup_card
    cached = lookup_card(parent_id)
    try:
        from lark_oapi.api.im.v1 import GetMessageRequest
        req = GetMessageRequest.builder().message_id(parent_id).build()
        resp = _client.im.v1.message.get(req)
        if not resp.success() or not resp.data or not resp.data.items:
            log.warning("fetch_parent_payload failed: id=%s code=%s",
                        parent_id, getattr(resp, "code", "?"))
            return (cached or "")[:2000], []
        m = resp.data.items[0]
        mtype = getattr(m, "msg_type", None) or getattr(m, "message_type", None)
        raw = m.body.content if getattr(m, "body", None) else "{}"
        try:
            content = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            content = {}
        log.info("fetch_parent_payload: id=%s mtype=%s", parent_id, mtype)
        if mtype == "text" and isinstance(content, dict):
            return content.get("text", "").strip(), []
        if mtype == "image" and isinstance(content, dict):
            image_key = content.get("image_key", "")
            if not image_key:
                return "", []
            b64, _ = download_image(_client, parent_id, image_key)
            return "", ([base64.b64decode(b64)] if b64 else [])
        if mtype == "post":
            data = content if isinstance(content, dict) else {}
            texts, imgs, _quotes, _files = _collect_post(_client, parent_id, data)
            return "".join(texts).strip()[:2000], imgs
        if mtype == "interactive":
            return (cached or _extract_card_text(content))[:2000], []
        return cached or "", []
    except Exception as exc:
        log.warning("fetch_parent_payload error: %s", exc)
        return cached or "", []


def _fetch_parent_text(parent_id: str) -> str:
    """Backward-compatible thin wrapper / 兼容旧调用,只取 text."""
    text, _imgs = _fetch_parent_payload(parent_id)
    return text


def _fetch_parent_files(parent_id: str) -> list[dict]:
    """Return file metas (file_key/file_name/file_size) referenced by a parent message.

    Walks parent message body and extracts file elements:
    - mtype == "file": {file_key, file_name, file_size} as single-element list
    - mtype == "post": iterate `content` paragraphs picking tag == "file"
    - Other mtypes / SDK errors / parse failures: []

    遍历父消息正文,挑出所有 file 元素返回 meta 列表;非 file/post 的父类型或异常一律返回 [].
    """
    if not parent_id or _client is None:
        return []
    try:
        from lark_oapi.api.im.v1 import GetMessageRequest
        req = GetMessageRequest.builder().message_id(parent_id).build()
        resp = _client.im.v1.message.get(req)
        if not resp.success() or not resp.data or not resp.data.items:
            return []
        m = resp.data.items[0]
        mtype = getattr(m, "msg_type", None) or getattr(m, "message_type", None)
        raw = m.body.content if getattr(m, "body", None) else "{}"
        try:
            content = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:
            return []
        if mtype == "file" and isinstance(content, dict):
            return [{
                "file_key": content.get("file_key", ""),
                "file_name": content.get("file_name", "") or "unnamed",
                "file_size": content.get("file_size", 0),
            }]
        if mtype == "post" and isinstance(content, dict):
            metas: list[dict] = []
            for para in (content.get("content") or []):
                for elem in para:
                    if isinstance(elem, dict) and elem.get("tag") == "file":
                        metas.append({
                            "file_key": elem.get("file_key", ""),
                            "file_name": elem.get("file_name", "") or "unnamed",
                            "file_size": elem.get("file_size", 0),
                        })
            return metas
        return []
    except Exception as exc:
        log.warning("fetch_parent_files error: %s", exc)
        return []


# ── 文件附件落盘 ─────────────────────────────────────────────────────────────

def _ingest_metas(client, message_id: str, chat_id: str,
                  metas: list[dict]) -> tuple[str, list[Path]]:
    """Pipe each file_meta through inbox_store.ingest_file.

    把多个 file_meta 全部跑一遍 inbox_store.ingest_file,合并 prompt 片段并返回路径列表.
    任一 meta 失败 → 整体回退 ("", []) 让上层走 ❌ 卡片.
    """
    snippets: list[str] = []
    paths: list[Path] = []
    for meta in metas:
        path, snippet = inbox_store.ingest_file(client, message_id, chat_id, meta)
        if path is None:
            return "", []
        snippets.append(snippet)
        paths.append(path)
    return "\n\n".join(snippets), paths


def _ingest_files(client, msg, chat_id: str, message_id: str) -> tuple[str, list[Path]]:
    """Single-file `msg_type == "file"` wrapper around _ingest_metas.

    msg.content JSON 解析出 file_key/file_name/file_size 后调 _ingest_metas.
    """
    try:
        content = json.loads(msg.content)
    except (json.JSONDecodeError, TypeError):
        return "", []
    meta = {
        "file_key": content.get("file_key", ""),
        "file_name": content.get("file_name", "") or "unnamed",
        "file_size": content.get("file_size", 0),
    }
    return _ingest_metas(client, message_id, chat_id, [meta])


# ── 消息事件处理 ─────────────────────────────────────────────────────────────
def on_message(data: P2ImMessageReceiveV1) -> None:
    """飞书 WebSocket 消息回调（同步上下文）。"""
    try:
        _on_message_inner(data)
    except Exception:
        log.exception("on_message 未捕获异常")


def _is_at_bot(msg) -> bool:
    """群消息：判断是否 @ 了本机器人。

    需要 CC_BRIDGE_BOT_OPEN_ID 环境变量。未配置时退化为"消息含任意 mention 即视为 @ 机器人"，
    此举会导致 A @ B 也触发，仅作启动调试用，正式运行务必填上 open_id。
    """
    mentions = getattr(msg, "mentions", None) or []
    if not mentions:
        return False
    if not BOT_OPEN_ID:
        return True  # 退化模式
    for m in mentions:
        mid = getattr(m, "id", None)
        if mid and getattr(mid, "open_id", "") == BOT_OPEN_ID:
            return True
    return False


def _strip_mentions(text: str, msg) -> str:
    """把 text 里的 @_user_N placeholder 全部去掉。"""
    mentions = getattr(msg, "mentions", None) or []
    for m in mentions:
        key = getattr(m, "key", "")
        if key:
            text = text.replace(key, "")
    return text.strip()


def _on_message_inner(data: P2ImMessageReceiveV1) -> None:
    msg = data.event.message if data.event else None
    if not msg:
        return

    # P2P 私聊全收；群聊只收 @ 机器人的消息
    if msg.chat_type == "p2p":
        pass
    elif msg.chat_type == "group":
        if not _is_at_bot(msg):
            return
    else:
        return

    message_id = msg.message_id
    if _dedup(message_id):
        return

    sender_id = ""
    if data.event.sender and data.event.sender.sender_id:
        sender_id = data.event.sender.sender_id.open_id or ""

    chat_id = msg.chat_id
    msg_type = msg.message_type

    log.info(
        "📨 收到消息: type=%s chat_type=%s chat_id=%s sender=%s",
        msg_type, msg.chat_type, chat_id, sender_id,
    )

    # 入口先清一下过期 pending,顺便把 LRU 控制在上限以内
    _cleanup_pending()

    # 提取文本
    text = ""
    image_bytes_list: list[bytes] = []
    file_paths: list[Path] = []

    pending_key = (chat_id, sender_id)

    if msg_type == "text":
        try:
            content = json.loads(msg.content)
            text = content.get("text", "").strip()
            text = _strip_mentions(text, msg)
        except (json.JSONDecodeError, TypeError):
            return

    elif msg_type == "image":
        # 纯图片消息：先存图，提示用户补充问题
        try:
            content = json.loads(msg.content)
            image_key = content.get("image_key", "")
            if image_key:
                b64, _ = download_image(_client, message_id, image_key)
                if b64:
                    image_bytes_list.append(base64.b64decode(b64))
        except Exception as exc:
            log.warning("图片处理失败: %s", exc)
            return
        if image_bytes_list:
            for b in image_bytes_list:
                _pending_put(pending_key, b)
            reply_rich_card(_client, message_id, "📷 已收到图片", "请问您有什么问题？", "blue")
            return

    elif msg_type == "post":
        # 富文本消息（可能包含图片+文字+引用块+附件）
        try:
            content = json.loads(msg.content)
            texts, post_imgs, quote_parts, post_file_metas = _collect_post(
                _client, message_id, content,
            )
            image_bytes_list.extend(post_imgs)
            text = _strip_mentions("".join(texts).strip(), msg)
            if not text and image_bytes_list and not post_file_metas:
                # post 有图无文字且没有附件：同纯图片处理，等用户补充问题
                for b in image_bytes_list:
                    _pending_put(pending_key, b)
                reply_rich_card(_client, message_id, "📷 已收到图片", "请问您有什么问题？", "blue")
                return
            # 命令（/cmd）不挂引用上下文，避免 message_handler 的 startswith("/") 判定被 [引用内容] 前缀绕过
            if quote_parts and not text.startswith("/"):
                ctx = "\n".join(quote_parts)
                text = f"[引用内容]\n{ctx}\n---\n{text}" if text else ctx
            # post 内含 file 元素 → 全部落盘并把 prompt 片段拼到 text 末尾
            if post_file_metas:
                prompt_extra, post_file_paths = _ingest_metas(
                    _client, message_id, chat_id, post_file_metas,
                )
                if not post_file_paths:
                    reply_rich_card(_client, message_id,
                                    "❌ 文件下载失败", "请重发或检查机器人权限。", "red")
                    return
                text = f"{text}\n\n{prompt_extra}" if text else prompt_extra
                file_paths.extend(post_file_paths)
        except Exception as exc:
            log.warning("富文本处理失败: %s", exc)
            return

    elif msg_type == "file":
        # 文件消息:落盘 + prompt 片段;失败 → ❌ 卡片不调度
        prompt_extra, file_paths = _ingest_files(_client, msg, chat_id, message_id)
        if not file_paths:
            reply_rich_card(_client, message_id,
                            "❌ 文件下载失败", "请重发或检查机器人权限。", "red")
            return
        text = prompt_extra  # file 消息本身没有用户文字,prompt 片段即正文

    else:
        return

    # 回复型引用：parent_id 有值且尚无引用上下文时，拉取父消息
    # 命令（/cmd）跳过：保持以 "/" 开头让 message_handler 走命令分支
    parent_id = getattr(msg, "parent_id", None) or ""
    if parent_id and not text.startswith("[引用内容]") and not text.startswith("/"):
        parent_text, parent_imgs = _fetch_parent_payload(parent_id)
        if parent_text:
            text = f"[引用内容]\n{parent_text}\n---\n{text}" if text else parent_text
        if parent_imgs:
            # 父图放最前,保持"先看到父消息内容,再看到当前补充"的视觉顺序
            image_bytes_list = parent_imgs + image_bytes_list

    # 父消息中的 file 元素也跟着落盘 — 命令跳过
    # ingest file elements from the parent message too — commands skip
    if parent_id and not text.startswith("/"):
        parent_metas = _fetch_parent_files(parent_id)
        if parent_metas:
            prompt_extra, parent_file_paths = _ingest_metas(
                _client, parent_id, chat_id, parent_metas,
            )
            if parent_file_paths:
                text = f"{text}\n\n{prompt_extra}" if text else prompt_extra
                file_paths.extend(parent_file_paths)

    if not text and not image_bytes_list:
        return

    # 有文字时，检查是否有待处理的图片并附上
    if text and not image_bytes_list and pending_key in _pending_images:
        image_bytes_list = _pending_pop(pending_key)
        log.info("附加待处理图片: %s n=%d", pending_key, len(image_bytes_list))

    # 单消息图片硬上限,Claude 一次能咀嚼的多模态条数有限
    if len(image_bytes_list) > _MAX_IMAGES_PER_MSG:
        dropped = len(image_bytes_list) - _MAX_IMAGES_PER_MSG
        image_bytes_list = image_bytes_list[:_MAX_IMAGES_PER_MSG]
        reply_rich_card(
            _client, message_id, "⚠️ 图片过多",
            f"超过单消息图片上限({_MAX_IMAGES_PER_MSG} 张),已丢弃后 {dropped} 张。",
            "orange",
        )

    # 提交到异步事件循环执行
    loop = _get_loop()
    asyncio.run_coroutine_threadsafe(
        handle_message(
            _client, chat_id, text,
            image_bytes_list=image_bytes_list,
            sender_id=sender_id,
            message_id=message_id,
            parent_id=parent_id,
            file_paths=file_paths,
        ),
        loop,
    )


# ── 启动 ─────────────────────────────────────────────────────────────────────
def start(cfg: Config) -> None:
    """从 cli 调用：注入配置 → 启动 WebSocket 长连接（阻塞）。"""
    global APP_ID, APP_SECRET, _client

    # 1. 注入配置到各模块的全局
    APP_ID = cfg.feishu.app_id
    APP_SECRET = cfg.feishu.app_secret

    claude_runner.configure(
        claude_bin=cfg.runtime.claude_bin,
        default_cwd=cfg.runtime.default_cwd,
        allowed_cwd_prefix=cfg.runtime.allowed_cwd_prefix,
        max_timeout=cfg.runtime.max_timeout,
        app_id=cfg.feishu.app_id,
        app_secret=cfg.feishu.app_secret,
        mcp_enabled=cfg.mcp.enabled,
    )
    thread_router.configure(
        default_cwd=cfg.runtime.default_cwd,
        allowed_cwd_prefix=cfg.runtime.allowed_cwd_prefix,
        max_concurrency=cfg.runtime.global_concurrency,
    )
    set_allowed_users(cfg.access.allowed_user_ids)
    set_outbox_config(cfg.outbox)

    inbox_store.configure(
        root=Path(cfg.inbox.root).expanduser(),
        inline_text_limit_kb=cfg.inbox.inline_text_limit_kb,
        gc_max_age_days=cfg.inbox.gc_max_age_days,
        gc_max_total_gb=cfg.inbox.gc_max_total_gb,
    )

    # 2. 构建飞书 client
    _client = _make_client()

    # 2.5 启动 inbox GC 后台 task
    # background inbox GC task — survives service lifetime via singleton lock.
    global _gc_task
    loop = _get_loop()
    _gc_task = asyncio.run_coroutine_threadsafe(inbox_store.gc_loop(), loop)
    log.info("inbox GC task scheduled (root=%s)", inbox_store.INBOX_ROOT)

    # 3. 单实例锁
    _acquire_singleton()
    try:
        log.info("feishu-happy 启动 — App ID: %s  PID: %d", APP_ID, os.getpid())
        if cfg.access.allowed_user_ids:
            log.info("白名单 %d 人", len(cfg.access.allowed_user_ids))
        else:
            log.info("白名单未启用（所有人可用）")

        # 4. 事件分发器
        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(on_message)
            .build()
        )

        # 5. WebSocket 长连接
        cli = lark.ws.Client(
            APP_ID,
            APP_SECRET,
            event_handler=handler,
            log_level=lark.LogLevel.INFO,
        )

        log.info("等待飞书消息…")
        cli.start()  # 阻塞
    finally:
        if _gc_task is not None:
            try:
                _gc_task.cancel()
            except Exception:
                pass
        _release_singleton()
