# feishu-happy 升级设计：图片/文件收发 + 定时任务

> 日期：2026-05-21
> 状态：Draft（待评审）
> 作者：liyijiang
>
> 注：旧版叫"共享文档 + 定时任务"是误解，把 company 的"飞书附件收发"看成了 CRDT 共享文档。本版按实际需求重写——飞书层面的图片/文件 IO 优化 + 定时任务移植。

## 1. 背景

`feishu-happy` 当前能力是 **飞书 ↔ Claude Code CLI** 的单进程桥接。用户私聊或 @ 机器人 → 进度卡片 → Claude 执行 → 结果回贴。已有结构清晰：

```
feishu_happy/
├── cli.py            # setup/run/stop/status/config
├── service.py        # WebSocket 长连接 + 消息分发
├── message_handler.py# 进度卡片 + todo 聚合 + Claude 调用
├── claude_runner.py  # 子进程跑 Claude Code（compress_image / save_temp_image）
├── thread_router.py  # 多会话/多目录路由
├── commands.py       # /new /stop /status /threads/...
├── feishu_sdk.py     # 飞书发卡/发文/上传图（无 upload_file）
└── config.py
```

`company` 项目（多 Agent / LangGraph / PG 后端）近期落地了几条对个人助理同样有用的能力：

1. **飞书图片收发**——压缩、`describe_image` 视觉降级、最近图查询、上传发图都已成熟，feishu-happy 是当年从 company 抽出来的，但只抽走了"收"的雏形（单图 + 待图缓存），"发"的链路还在一半（`feishu_sdk.upload_image / send_image_file` 已有，但 message_handler 从不调用）。
2. **飞书文件收发**——company 通过 `_ingest_uploaded_file()` 把 `msg_type=file` 落到本地 `_inbox/` 并 inline 文本到 prompt；通过 `upload_file / send_file_msg` 上传发回。feishu-happy **完全没接** `msg_type=file`（在 `service.py` 直接 `else: return`），feishu_sdk 也没有 `upload_file`。
3. **定时任务（AgentScheduler）**——每个 Agent 进程内嵌的调度器，支持 cron / delay / event 触发，3 种执行模式（agent LLM / direct 工具 / webhook），PG NOTIFY 热更新，`agent_task_runs` 落库。feishu-happy 完全没有此能力。

## 2. 设计目标 / 非目标

**目标：**

- **图片收发**：把现有"半边"补成完整闭环；多图、引用图、TTL 清理、Claude 主动发图。
- **文件收发**：从 0 接入 `msg_type=file`（包括引用块里的文件）；Claude 主动发文件；inbox 目录管理与 GC。
- **定时任务**：单进程版 LocalScheduler，cron/delay 触发，3 种执行模式，本地 JSON 持久化 + JSONL 历史；与 company schema 兼容。
- 不破坏现有 `/new /threads /status` 命令体验，不破坏现有 thread 路由。
- 关键路径 pytest 覆盖（不依赖飞书 mock）。

**非目标：**

- 不引入 Redis / PostgreSQL / LangGraph。
- 不做 CRDT 共享文档（这是 company 多 agent 才需要的能力）。
- 不做团队多用户协同。
- 不做飞书云文档（`docx_*` API）操作——本期只做附件级文件 IO。
- 不做 Web UI；所有交互通过飞书消息 + 命令。

## 3. 架构概览

```
                ┌──────────────────────────────────────────────┐
飞书消息 ──→    │  service.on_message                          │
  text/image   │     │  消息归一化（提取文本/图/文件）              │
  post/file    │     ▼                                          │
  /quote       │  message_handler.handle_message               │
                │     │ inbox 落盘 + 命令分发 + prompt 拼装        │
                │     ├──/schedule /tasks /cancel-task → task_cmd│
                │     │                                          │
                │     └─→ claude_runner ───→ Claude Code CLI     │
                │                              │  (Read / Write / │
                │                              │   send_to_user)  │
                └────────────────────────┬─────┘                  │
                                         │                        │
                       ┌─────────────────┼────────────────┐       │
                       ▼                 ▼                ▼       │
              ┌────────────────┐ ┌──────────────┐ ┌─────────────┐ │
              │  inbox_store   │ │ outbox_relay │ │  scheduler  │ │
              │  /inbox/<...>/ │ │ 检测生成文件  │ │ tasks.json  │ │
              │  原始文件落盘   │ │ → upload_file│ │ asyncio loop│ │
              └────────────────┘ └──────┬───────┘ └──────┬──────┘ │
                                        │                │        │
                                        └────────────────┘        │
                                              │                   │
                                              ▼                   │
                                        feishu_sdk                │
                                        (upload/send)             │
                                                                  │
                              ───── 后台周期 ─────                  │
                                inbox GC 7d                       │
```

新增/改动模块：

```
feishu_happy/
├── service.py            # 改：归一化收 file/post-file/quote-file，多图列表
├── message_handler.py    # 改：image_bytes_list / file_paths 流转
├── claude_runner.py      # 改：保留 image，新增 file_paths（已有 prompt 注入风格）
├── feishu_sdk.py         # 改：补 upload_file / send_file_msg / multi-image 接收
├── inbox_store.py        # 新：inbox 路径管理 + GC
├── outbox_relay.py       # 新：发图/发文件辅助 + Claude 出参检测
├── scheduler.py          # 新
├── task_commands.py      # 新
└── commands.py           # 改：注册新命令
```

## 4. Feature 1 — 飞书图片收发优化

### 4.1 现状

| 路径 | 状态 |
|---|---|
| 收纯 image 消息 | ✅ 单图缓存 → 提示问题 |
| 收 post（图+文） | ✅ 但只挑第一张图 |
| 收引用消息中的图 | ❌ `_fetch_parent_text` 只抠文本 |
| 待图缓存（pending） | ⚠️ 无 TTL，键泄漏 |
| 发图（飞书侧 SDK） | ✅ `upload_image / send_image_file` 已有 |
| 发图（Claude → 飞书） | ❌ message_handler 从不调用，Claude 没法主动发图 |

### 4.2 改动

#### 4.2.1 多图支持

`service.py` 把 `_pending_images: dict[key, bytes]` 改为 `dict[key, list[bytes]]`，post 解析时枚举所有 `tag=img` 元素。`compress_image()` 已经能逐张处理。

```python
# service.py
_pending_images: dict[tuple[str, str], list[bytes]] = {}
_pending_images_at: dict[tuple[str, str], float] = {}   # TTL 标记

# 收 post 多图
for elem in para_blocks:
    if elem.get("tag") == "img":
        b64, _ = download_image(_client, message_id, elem["image_key"])
        if b64:
            image_bytes_list.append(base64.b64decode(b64))
```

`message_handler.handle_message(image_bytes: bytes | None=None)` 改成 `image_bytes_list: list[bytes] | None=None`，旧字段保留 1 条调用兼容期。`save_temp_image` 循环落盘出多张路径。

#### 4.2.2 引用消息含图

`_fetch_parent_text(parent_id)` 当前只抠文本。增加 `_fetch_parent_payload(parent_id) → (text, list[bytes])`：

- `mtype == "image"`：直接 `download_image`
- `mtype == "post"`：递归挑 img 列表
- `mtype == "interactive"`：保留旧 _extract_card_text，无图

调用方在 `_on_message_inner` 把这部分图也并到 `image_bytes_list`。

#### 4.2.3 待图缓存 TTL

多了个 `_pending_images_at` 时间戳，在 `_on_message_inner` 入口先清理过期项（默认 5 分钟）。pending key 有上限 200，LRU 淘汰。

```python
_PENDING_TTL = 300
def _cleanup_pending():
    now = time.time()
    expired = [k for k, t in _pending_images_at.items() if now - t > _PENDING_TTL]
    for k in expired:
        _pending_images.pop(k, None)
        _pending_images_at.pop(k, None)
```

#### 4.2.4 Claude 主动发图

两条路：

**方案 A（推荐）：Bash 工具自动检测**

`message_handler` 在结果阶段扫一遍 Claude 子进程的 cwd，找出"本次会话内新增"的 `*.png/*.jpg/*.svg` 文件，按 mtime 排序自动 `send_image_file`。

实现细节：

- `outbox_relay.py` 提供 `scan_new_images(cwd, since_ts) → list[Path]`
- session 开始时记录 `before_ts = time.time()`，结束时拿 `cwd` 跑 `scan_new_images(cwd, before_ts)`
- 每张图发前过 `Pillow.verify` 不损坏才发；超 10 MB 跳过
- 上限 5 张/会话，避免一次刷屏

**方案 B（备选）：约定语法**

Claude 在结果文本里写 `[send-image:/abs/path.png]`，handler 提取并发送。

A 自动化，对 Claude 零教学成本；B 显式可控但需要在 system prompt 教 Claude 这个语法。**MVP 只做 A**，B 留作 fallback。

#### 4.2.5 fetch_recent_image 工具暴露

复用 feishu_sdk 已有 `fetch_recent_image()`。新增 MCP 工具 `feishu_recent_image()` 让 Claude 主动调用——场景："上面那张图怎么处理"——Claude 不靠用户重发也能找回近 2 分钟内的图。MVP **不做**，等真有需求再加。

## 5. Feature 2 — 飞书文件收发

### 5.1 现状

| 路径 | 状态 |
|---|---|
| 收 file 消息 | ❌ `else: return` 直接丢弃 |
| 收引用块中的 file | ❌ |
| 文件落盘 inbox | ❌ |
| 文件 inline 文本进 prompt | ❌ |
| 上传文件 SDK | ❌ feishu_sdk 没有 |
| Claude 主动发文件 | ❌ |

### 5.2 收文件流水线（移植 company `_ingest_uploaded_file`）

`service.py` 的 `msg_type` 判断分支补一条：

```python
elif msg_type == "file":
    text, file_paths = _ingest_files(_client, msg, chat_id)
    if not text:
        reply_rich_card(_client, message_id, "❌ 文件下载失败", "...", "red")
        return
    # 沿用现有路径走 handle_message（多文件路径 + 文本说明都进 prompt）
```

`inbox_store.py` 实现：

```python
INBOX_ROOT = Path.home() / ".feishu-happy" / "inbox"
TEXT_EXTS = {".txt",".md",".py",".js",".ts",".tsx",".json",".yaml",".yml",
             ".toml",".csv",".log",".sh",".env.example",".html",".css"}
INLINE_LIMIT = 8 * 1024  # 单文件 inline 上限 8KB

def ingest_file(client, message_id, chat_id, file_meta) -> tuple[Path, str]:
    """下载到 inbox/<chat_short>/<mid_short>/<name>，返回 (路径, prompt 片段)"""
    chat_short = (chat_id or "")[-8:]
    mid_short = (message_id or "")[-8:]
    save_path = INBOX_ROOT / chat_short / mid_short / file_meta["file_name"]
    save_path.parent.mkdir(parents=True, exist_ok=True)
    if not save_path.exists():
        download_file_resource(client, message_id, file_meta["file_key"], str(save_path))
    inline = ""
    if save_path.suffix.lower() in TEXT_EXTS and save_path.stat().st_size <= INLINE_LIMIT * 4:
        try:
            txt = save_path.read_text(encoding="utf-8", errors="replace")
            if len(txt.encode("utf-8")) > INLINE_LIMIT:
                txt = txt[:INLINE_LIMIT // 2] + "\n…(截断,完整请用 Read 工具读)"
            inline = f"\n\n【文件内容】\n```\n{txt}\n```"
        except Exception: pass
    return save_path, (
        f"【附带文件】{file_meta['file_name']} (大小 {save_path.stat().st_size} bytes)\n"
        f"绝对路径: {save_path}\n"
        f"如需查看完整内容，请用 Read 工具读这个绝对路径。{inline}"
    )
```

post / quote 含 file 的处理同上，`service.py` 用同一 `_ingest_files()` 解析多个 file_key。

### 5.3 inbox 目录管理

```
~/.feishu-happy/inbox/
├── ou_xx12/                   # chat_id 后 8 位
│   ├── om_xx34/               # message_id 后 8 位
│   │   └── 月报.pdf
│   └── om_yy56/
│       └── data.csv
```

后台 GC 任务（asyncio loop 每天跑一次）：

- 删除 7 天前未访问过的子目录（按 dir mtime 判断）
- 整体上限 1 GB，超出按 LRU 删旧目录

写在 `inbox_store.gc_loop()`，由 service.start() 启动。

### 5.4 发文件链路

`feishu_sdk.py` **新增** `upload_file()` 和 `send_file_msg()`，直接照搬 company 实现（带 30 MB 上限 + 扩展名 → file_type 映射）。

`outbox_relay.py` 新增 `scan_new_files(cwd, since_ts, exclude_exts) → list[Path]`：

- exclude_exts = `{.png, .jpg, .svg, .gif}` 因为图走 image 通道
- 与 `scan_new_images` 共用底层遍历，参数化筛选

handler 流程：

```python
# session 开始
before_ts = time.time()
# ... Claude run ...
# session 结束
new_imgs = outbox_relay.scan_new_images(thread.cwd, before_ts)
new_files = outbox_relay.scan_new_files(thread.cwd, before_ts, exclude_exts={".png",...})
for img in new_imgs[:5]:
    feishu_sdk.send_image_file(client, chat_id, str(img))
for f in new_files[:3]:
    feishu_sdk.send_file_msg(client, chat_id, str(f))
```

**对外行为可关闭**：`config.toml [outbox] auto_send_images = true / auto_send_files = false`。文件默认关，避免 Claude 改了一堆 .py 都被发回飞书；图通常是用户期望的（生成的图、screenshot）。

### 5.5 Claude 主动发文件（MCP 工具）

为了不依赖"扫 cwd"的启发式，给 Claude 一个明确工具：

`mcp_server.py` 启动本地 stdio MCP server，暴露：

- `feishu_send_file(path: str, caption?: str)` → ok
- `feishu_send_image(path: str, caption?: str)` → ok
- （扩展） `feishu_list_inbox(message_id?)` → 列出本会话上传过的文件

`claude_runner` 启动子进程时通过 `--mcp-config` 注入。chat_id 通过环境变量 `FEISHU_HAPPY_CHAT_ID` 传给 MCP server，MCP 端从环境读后调 feishu_sdk。

这条路是**显式**的，Claude 知道何时该发；扫 cwd 是**自动**的，作为兜底。两者都保留。

## 6. Feature 3 — 定时任务

### 6.1 设计简化（vs company）

| 维度 | company | feishu-happy |
|---|---|---|
| 配置存储 | PG + HTTP API | 本地 JSON `tasks.json` |
| 历史 | PG `agent_task_runs` 表 | JSONL `task_runs.jsonl` |
| 热更新 | PG NOTIFY differential | 文件 mtime 5s 轮询 |
| 触发器 | cron / delay / event | cron / delay (event/webhook 后置) |
| 执行模式 | agent / direct / webhook | agent / direct (webhook 后置) |
| 输出 | `output_to: chat:/user:/webhook:` | 同 |
| catch-up | P1.1 last_run_at | 同（移植） |
| 超时 | P1.3 wait_for | 同（移植） |

### 6.2 配置 schema（与 company 兼容）

`~/.feishu-happy/tasks.json`：

```jsonc
[
  {
    "id": "t-001",
    "name": "每天晨报",
    "enabled": true,
    "trigger": { "type": "cron", "cron": "0 9 * * *" },
    "execution_mode": "agent",
    "prompt": "看一眼我昨天 commit，把要点整理一下",
    "output_to": "chat:oc_xxxx",
    "timeout_seconds": 300,
    "last_run_at": null
  },
  {
    "id": "t-002",
    "name": "5 分钟后提醒",
    "enabled": true,
    "trigger": { "type": "delay", "delay_seconds": 300, "fire_at": 1747805400 },
    "execution_mode": "agent",
    "prompt": "提醒我 review PR #123",
    "output_to": "user:ou_xxxx",
    "one_shot": true
  },
  {
    "id": "t-003",
    "name": "周五下班发周报",
    "enabled": true,
    "trigger": { "type": "cron", "cron": "0 18 * * 5" },
    "execution_mode": "direct",
    "direct_actions": [
      { "tool": "git_log_summary", "args": { "since": "monday" } },
      { "tool": "feishu_send_text", "args": { "chat_id": "oc_xxxx",
                                              "text": "{{git_log_summary.result}}" } }
    ]
  }
]
```

### 6.3 核心 API（`scheduler.py`）

```python
class LocalScheduler:
    def __init__(self,
                 tasks_path: Path,
                 runs_path: Path,
                 agent_fn: Callable[[str, dict], Awaitable[str]],
                 output_fn: Callable[[str, str, str], Awaitable[None]],
                 tools: dict[str, Callable] | None = None):
        ...
    async def start(self): ...
    async def stop(self): ...
    async def reload(self): ...                # mtime 变了调用
    async def run_once(self, task_id: str): ...
    async def add(self, cfg: dict) -> str: ...
    async def update(self, task_id: str, patch: dict): ...
    async def cancel(self, task_id: str): ...
    async def list(self) -> list[dict]: ...
```

每个 enabled cron 任务对应 `_cron_loop`（结构与 company 一致，简化掉 trigger.event/webhook 分支）：

```python
async def _cron_loop(self, task_id, cfg):
    cron = croniter(cfg["trigger"]["cron"], datetime.now())
    # P1.1 catch-up
    last_run = cfg.get("last_run_at")
    if last_run:
        prev = croniter(cfg["trigger"]["cron"], datetime.now()).get_prev(datetime).timestamp()
        if last_run < prev:
            log.warning("[%s] missed last fire, catching up", task_id)
            await self._fire(task_id, cfg)
    while True:
        next_t = cron.get_next(datetime).timestamp()
        await asyncio.sleep(max(0, next_t - time.time()))
        try:
            await asyncio.wait_for(
                self._fire(task_id, cfg),
                timeout=cfg.get("timeout_seconds", 300),
            )
        except asyncio.TimeoutError:
            await self._record_run(task_id, "timeout", "")
        except Exception as exc:
            await self._record_run(task_id, "error", str(exc))
```

### 6.4 执行模式

- **agent**：`result = await agent_fn(prompt, context)` → output_fn。`agent_fn` 跑独立 thread_id（如 `__sched/<task_id>`），不抢用户 thread。
- **direct**：串行调 `direct_actions`，移植 company `_interpolate()`（`{{tool.result}}` 模板替换）。最后一个 result 给 output_fn。
- **webhook**：MVP 不做，schema 留位。

### 6.5 输出路由

```python
async def feishu_output(output_to: str, task_name: str, result: str):
    kind, target = output_to.split(":", 1)
    if kind == "chat":
        await send_card(client, target, f"⏰ {task_name}", result, "blue")
    elif kind == "user":
        chat_id = await _open_p2p_chat(client, target)  # 缓存到内存
        await send_card(client, chat_id, f"⏰ {task_name}", result, "blue")
    # webhook 留位
```

### 6.6 命令

| 命令 | 行为 |
|---|---|
| `/schedule <cron> <prompt>` | cron 任务，output_to=当前 chat |
| `/remind <duration> <prompt>` | delay 任务（"30m" "2h" "明天 9 点"——简易解析） |
| `/tasks` | 列出（id + name + 下次触发 + last_run） |
| `/cancel-task <id>` | 取消 |
| `/run-task <id>` | 立即触发一次（debug） |

### 6.7 MCP 工具

- `schedule_task(cron, prompt, output_to?, name?)` → task_id
- `delay_task(delay_seconds, prompt, output_to?, name?)` → task_id
- `cancel_scheduled_task(task_id)` → ok
- `list_scheduled_tasks()` → task[]

让 Claude 在对话里主动设提醒，例如"那帮你设个明天 9 点的提醒" → 自动调 `delay_task`，不需用户敲命令。

### 6.8 与 service 集成

```python
# service.start()
scheduler = LocalScheduler(
    tasks_path=Path.home()/".feishu-happy"/"tasks.json",
    runs_path=Path.home()/".feishu-happy"/"task_runs.jsonl",
    agent_fn=lambda prompt, ctx: claude_runner.run_oneshot(prompt, ctx),
    output_fn=feishu_output_fn(_client),
    tools=load_direct_tools(),
)
loop = _get_loop()
asyncio.run_coroutine_threadsafe(scheduler.start(), loop)
asyncio.run_coroutine_threadsafe(_watch_tasks_file(scheduler), loop)
asyncio.run_coroutine_threadsafe(inbox_store.gc_loop(), loop)
```

## 7. 文件结构

```
feishu_happy/
├── cli.py
├── service.py              # 改：file 分支 + 多图 + 启动 scheduler/inbox_gc
├── message_handler.py      # 改：image_bytes_list / file_paths / outbox 检测
├── claude_runner.py        # 改：file_paths prompt 注入
├── thread_router.py
├── commands.py             # 改：注册 /schedule /remind /tasks /cancel-task /run-task
├── config.py               # 改：[scheduler] [inbox] [outbox] [mcp] 节
├── feishu_sdk.py           # 改：补 upload_file / send_file_msg
│
├── inbox_store.py          # 新：ingest_file / gc_loop
├── outbox_relay.py         # 新：scan_new_images / scan_new_files / send_*
├── scheduler.py            # 新
├── task_commands.py        # 新
├── mcp_server.py           # 新（stdio MCP，暴露 feishu_send_* + schedule_*）
└── tools/
    ├── feishu_io_tools.py  # 新（MCP 工具实现）
    └── task_tools.py       # 新

doc/design/
└── 2026-05-21-upgrade-shared-doc-and-scheduler.md   # 本文（旧名暂留）

tests/
├── test_inbox_store.py     # 新
├── test_outbox_relay.py    # 新
├── test_scheduler.py       # 新
└── test_message_handler.py # 改：覆盖多图 + file 输入
```

## 8. 配置变更

```toml
[inbox]
root = "~/.feishu-happy/inbox"
inline_text_limit_kb = 8
gc_max_age_days = 7
gc_max_total_gb = 1

[outbox]
auto_send_images = true       # session 结束自动扫 cwd 发新图
auto_send_files = false       # 默认关
max_images_per_session = 5
max_files_per_session = 3
exclude_exts = [".pyc", ".log"]

[scheduler]
enabled = true
tasks_path = "~/.feishu-happy/tasks.json"
runs_path = "~/.feishu-happy/task_runs.jsonl"
default_timeout_seconds = 300
mtime_poll_seconds = 5

[mcp]
enabled = true                # 启动本地 stdio MCP 暴露 feishu_*/schedule_*
```

`feishu-happy setup` 末尾加几道询问：是否启用调度器 / MCP / outbox 自动发文件。

## 9. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| outbox 自动扫 cwd 误发敏感文件 | 隐私泄漏 | 默认关 file 自动发；图也带扩展白名单；尺寸上限；session 内最多 N 个 |
| inbox 落盘后磁盘膨胀 | 占空间 | GC 7 天 + 1 GB 双触发 |
| 文件下载失败但 prompt 已发出 | Claude 拿到死路径 | _ingest_files 失败立即返回 ❌ 卡片，不进 handle_message |
| 多图 prompt 太长（用户一次甩 8 张） | 卡片/上下文爆 | 单消息图数上限 6（多余忽略 + 提示） |
| 调度任务跑 Claude 与人在线对话冲突 | thread 锁互抢 | 调度任务用独立 `__sched/<task_id>` thread_key |
| tasks.json 被改坏 | 调度器崩 | reload 失败保留旧配置 + 日志告警，不停服 |
| catch-up 误触发重跑 | 重复打扰 | last_run_at 严格大于 prev_fire 才跳过 |
| MCP server 暴露发文件 | Claude 滥用 | size/extension 校验；可选审计日志 |

## 10. 测试策略

- **`test_inbox_store.py`**：text/binary 区分；inline 截断；中文文件名；同一 message_id 重复 ingest 幂等；GC 删旧目录
- **`test_outbox_relay.py`**：scan_new_images 时间窗；扩展名筛选；损坏图过滤；上限截断
- **`test_scheduler.py`**：cron 触发；delay one_shot；reload diff；timeout；catch-up；direct mode 插值
- **`test_message_handler.py`**（新增 case）：多图 list；引用消息含图；file 路径注入 prompt
- **手工冒烟**：上传一张 PNG / 一份 .pdf / 设一个 5 分钟提醒，验证全链路

## 11. 落地路线（MVP → 完整）

| 阶段 | 范围 | 验收 |
|---|---|---|
| **MVP-1** 图片闭环 | 多图 list；引用图；TTL；outbox 自动发图 | 用户发多图 → Claude 分析 → 生成新图 → bot 自动发回 |
| **MVP-2** 文件收 | service file 分支；inbox_store；inline 文本 | 用户上传 .pdf/.csv → Claude 用 Read 读到 → 回答 |
| **MVP-3** 文件发 | feishu_sdk.upload_file；outbox_relay scan_new_files；MCP `feishu_send_file` | Claude 生成 .md → 通过 MCP 发回飞书 |
| **MVP-4** 调度 cron+delay | LocalScheduler；命令；agent 模式；输出路由 | "明天 9 点提醒我" → 翌日准时收到卡片 |
| **MVP-5** 调度 direct + 热更新 | direct_actions 插值；mtime 轮询；catch-up；JSONL 历史 | 改 tasks.json 不重启生效；进程重启后漏跑能补 |
| **可选** | webhook 触发；event 触发；MCP `feishu_recent_image` | 视实际需求 |

## 12. 与 company 的边界

- **不共享** Redis / PG / API server。
- **共享** schema（`trigger / execution_mode / output_to / direct_actions[].tool/args`）—— 未来若要让 company 后端推送任务到 feishu-happy 或反向，可零成本对接。
- **共享** 飞书 SDK 风格（`feishu_sdk.py` 直接照搬 company `feishu/sender.py` 函数签名）—— 升级 company 代码时可以直接 cherry-pick。

## 13. 决策记录（已确认）

| # | 议题 | 决策 |
|---|---|---|
| 1 | outbox 默认行为 | **图自动发 / 文件默认关**（可在 `[outbox]` 配置覆盖） |
| 2 | inbox 路径 | **`~/.feishu-happy/inbox/`** 全局集中存放,不写入用户工程 cwd |
| 3 | MCP server 进程模型 | **stdio 子进程**,由 service 拉起、claude_runner 通过 `--mcp-config` 注入 |
| 4 | 图片去重 | **不合并**,依赖 feishu_sdk 已有的 mid 级去重 |
| 5 | 任务时区 | **本地时区**,`tasks.json` schema 暂不开放 `tz` 字段 |
| 6 | 调度任务白名单 | **绕过 `ALLOWED_USER_IDS` 检查**,任务为配置态而非用户态 |

---

**下一步:** 进入 writing-plans 阶段产出实现 plan（按 §11 MVP 拆 5 个独立 plan,每个 plan 独立 worktree 实现）。
