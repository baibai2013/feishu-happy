# MVP-3: 文件回发 + MCP 主动工具 实施 plan

> 配套设计:[doc/design/2026-05-21-feishu-io-and-scheduler-v1.md](../design/2026-05-21-feishu-io-and-scheduler-v1.md) §5.4 - §5.5
> 配套规划:[../design/2026-05-21-feishu-io-and-scheduler-v1.md §11](../design/2026-05-21-feishu-io-and-scheduler-v1.md) MVP-3 行
> 日期:2026-05-21
> 作者:liyijiang
> 状态:待实施

**Goal:** 给 feishu-happy 加上 Claude → 飞书 文件回发链路;Claude 生成的非图片文件(.md/.pdf/.csv/.zip 等)能通过两条独立通道回到飞书:① 自动扫 cwd 兜底(默认关),② 显式 MCP 工具主动调用。

**Architecture:** 扫 cwd 是兜底——session 结束时按 `before_ts` 比对 mtime 找出新文件,默认关 (`auto_send_files=false`),开启后单次最多发 3 个,与 MVP-1 的 `scan_new_images` 共用底层遍历;MCP 工具是显式入口——`feishu_happy/mcp_server.py` 用 stdio transport 暴露 `feishu_send_file / feishu_send_image / feishu_list_inbox` 三个工具,由 `claude_runner` 通过 `--mcp-config` 注入子进程,chat_id 经环境变量 `FEISHU_HAPPY_CHAT_ID` 传递,MCP 进程内复用主进程 `feishu_sdk` 直发,无需 RPC 回主进程。两通道共用 `feishu_sdk.upload_file/send_file_msg`,size/扩展名校验集中在 SDK 层。

**Tech Stack:** Python 3.11+、lark-oapi(已有)、`mcp` 包(stdio transport,新增依赖)、Pillow(已有)、pytest + pytest-asyncio(dev 依赖)、`monkeypatch`/`tmp_path` mock 飞书 API 与磁盘。

---

## 0. 前置依赖与契约

本 MVP 严格依赖 MVP-1 与 MVP-2 已落地的产物。即便它们目前在 repo 里还不存在(grep 验证 `outbox_relay.py / inbox_store.py` 都未创建),本 plan 按设计文档 §4.2.4 / §5.2 / §5.3 当作**契约**对接,实施时若发现接口偏离则就地修正契约说明并继续推进。

| 依赖项 | 来源 | 本 MVP 使用方式 |
|---|---|---|
| `feishu_happy/outbox_relay.py::scan_new_images(cwd, since_ts) → list[Path]` | MVP-1 §4.2.4 | 任务 3 在同模块旁添加 `scan_new_files`,共用底层遍历 |
| `feishu_happy/inbox_store.py::INBOX_ROOT / ingest_file / gc_loop` | MVP-2 §5.2-5.3 | 任务 9 实现 `feishu_list_inbox` 时只读访问 `INBOX_ROOT`,不耦合 ingest 内部结构 |
| `service.py` 已挂载 `inbox_store.gc_loop()` 到 asyncio loop | MVP-2 §5.3 | 本 MVP 不动,只在任务 6 的 service.start 路径里加挂 `mcp_server.start()` |
| `message_handler.handle_message` session 结束已 `outbox_relay.scan_new_images` | MVP-1 §4.2.4 | 任务 4 在同位置追加 `scan_new_files`,逻辑紧贴现有图扫描 |

**若实施时发现 MVP-1/2 未完成**:先停下,在 `doc/plans/` 下补 MVP-1 / MVP-2 plan,本 plan 排队。**绝不**在本 MVP 把 MVP-1/2 的范围吞进来。

---

## 1. 任务清单

10 个核心任务 + 1 个端到端冒烟,按依赖顺序排列。

### 任务 1 — `feishu_sdk.upload_file()`

**目标**:把本地文件上传飞书拿 `file_key`;扩展名 → `file_type` 映射 + 30 MB 上限。**直接 cherry-pick** company `feishu/sender.py:618-666`(已读源码,签名一致)。

**改动文件**
- `feishu_happy/feishu_sdk.py` — 新增模块级常量 + 函数
- 顶部 `from lark_oapi.api.im.v1 import` 列表追加 `CreateFileRequest, CreateFileRequestBody`

**实现要点**(照搬 company,不要发明)
```python
# 与 company sender.py:622 同名同结构,便于以后 cherry-pick
_FILE_TYPE_BY_EXT = {
    ".pdf": "pdf",
    ".doc": "doc", ".docx": "doc",
    ".xls": "xls", ".xlsx": "xls", ".csv": "xls",
    ".ppt": "ppt", ".pptx": "ppt",
    ".mp4": "mp4", ".mov": "mp4",
    ".opus": "opus",
}
_FILE_MAX_BYTES = 30 * 1024 * 1024  # 30 MB,飞书文档限制


def upload_file(client: lark.Client, file_path: str) -> str | None:
    """本地文件 → 飞书 file_key;失败返回 None;不抛异常。"""
    p = Path(file_path)
    if not p.is_file():
        log.error("upload_file: 文件不存在 %s", file_path); return None
    size = p.stat().st_size
    if size <= 0:
        log.error("upload_file: 文件为空 %s", file_path); return None
    if size > _FILE_MAX_BYTES:
        log.error("upload_file: %s 超过 30MB 上限 (%.1fMB)", p.name, size/1024/1024)
        return None
    file_type = _FILE_TYPE_BY_EXT.get(p.suffix.lower(), "stream")
    try:
        with open(p, "rb") as f:
            body = (CreateFileRequestBody.builder()
                    .file_type(file_type).file_name(p.name).file(f).build())
            req = CreateFileRequest.builder().request_body(body).build()
            resp = client.im.v1.file.create(req)
        if not resp.success() or not resp.data or not resp.data.file_key:
            log.error("upload_file failed: %s %s", resp.code, resp.msg); return None
        return resp.data.file_key
    except Exception as exc:
        log.error("upload_file error: %s", exc); return None
```

**测试**`tests/test_feishu_sdk_file.py::test_upload_file_*`
- `test_upload_file_ok` — `monkeypatch` `client.im.v1.file.create` 返回 `data.file_key="file_xxx"`,真实小 fixture(`tests/fixtures/sample.pdf`,10 字节伪 PDF 头 `%PDF-1.4\n%`),断言返回 `"file_xxx"` + 调用 body 的 `file_type=="pdf"`。
- `test_upload_file_oversize` — `monkeypatch.setattr(Path, "stat", lambda self: SimpleNamespace(st_size=31*1024*1024))`,断言返回 `None`、`client.im.v1.file.create` **未被调用**。
- `test_upload_file_extension_mapping` — 用 `.csv/.docx/.pdf/.bin` 4 个临时文件,各调一次,捕获 `body.file_type`,断言 `["xls","doc","pdf","stream"]`。
- `test_upload_file_missing` — 不存在路径,返回 `None` + 不调用 SDK。

```bash
pytest tests/test_feishu_sdk_file.py::test_upload_file_ok \
       tests/test_feishu_sdk_file.py::test_upload_file_oversize \
       tests/test_feishu_sdk_file.py::test_upload_file_extension_mapping \
       tests/test_feishu_sdk_file.py::test_upload_file_missing -v
# 期望:4 passed
```

---

### 任务 2 — `feishu_sdk.send_file_msg()`

**目标**:组合 `upload_file` + 发 `msg_type=file` 消息。

**改动文件**:`feishu_happy/feishu_sdk.py`(继续追加,在 `upload_file` 之后)。

**实现**(照搬 company sender.py:669-691)
```python
def send_file_msg(client: lark.Client, chat_id: str, file_path: str,
                  caption: str | None = None) -> bool:
    """上传 + 发 file 消息。caption 不为空时,在 file 消息后追发一条 text。"""
    file_key = upload_file(client, file_path)
    if not file_key:
        return False
    body = (CreateMessageRequestBody.builder()
            .receive_id(chat_id).msg_type("file")
            .content(json.dumps({"file_key": file_key})).build())
    req = (CreateMessageRequest.builder()
           .receive_id_type("chat_id").request_body(body).build())
    resp = client.im.v1.message.create(req)
    if not resp.success():
        log.error("send_file_msg failed: %s %s", resp.code, resp.msg)
        return False
    if caption:
        try:
            send_text(client, chat_id, caption)
        except Exception as exc:
            log.warning("send_file_msg caption send failed: %s", exc)
    return True
```

**注意**:design §5.5 说 MCP 工具有 `caption?` 参数,所以这里 SDK 层就支持(让 caption 与 file 两条消息粒度可独立失败,符合"错误隔离")。

**测试**`tests/test_feishu_sdk_file.py::test_send_file_msg_*`
- `test_send_file_msg_ok` — `monkeypatch` 让 `upload_file` 返回 `"file_xxx"`、`message.create` 返回 success;断言整体返回 True、`message.create` 收到的 content JSON 包含 `"file_key":"file_xxx"`。
- `test_send_file_msg_upload_fail` — `monkeypatch` `upload_file` 返回 None,断言整体 False、`message.create` **未被调用**。
- `test_send_file_msg_with_caption` — 同 OK 路径,但 caption=`"see attached"`,断言 `client.im.v1.message.create` 被调用 2 次(file + text)。
- `test_send_file_msg_caption_failure_isolated` — caption 发送抛异常,主返回值仍为 True(file 已发出去就算成功)。

```bash
pytest tests/test_feishu_sdk_file.py -v
# 期望:全部 8 个 file 相关 case 通过
```

---

### 任务 3 — `outbox_relay.scan_new_files()`

**目标**:扫 cwd 找 `since_ts` 之后 mtime 的非图非排除扩展名文件。与 MVP-1 `scan_new_images` 共用底层遍历(参数化筛选)。

**前置依赖**:MVP-1 已实现 `scan_new_images(cwd, since_ts) → list[Path]`(契约:返回时间正序的绝对路径列表,过滤损坏/超大图)。

**改动文件**:`feishu_happy/outbox_relay.py`(已存在,新增函数)。

**实现**
```python
# 与图扩展名互斥(图走 image 通道)
DEFAULT_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"})
# 用户配置可追加(通常加 .pyc / .log / __pycache__ 这类噪音)
DEFAULT_EXCLUDE_EXTS_EXTRA = frozenset({".pyc", ".log"})


def scan_new_files(
    cwd: str | Path,
    since_ts: float,
    exclude_exts: set[str] | frozenset[str] = DEFAULT_IMAGE_EXTS | DEFAULT_EXCLUDE_EXTS_EXTRA,
    *,
    max_size_bytes: int = 30 * 1024 * 1024,
    max_results: int = 32,  # 上限不等于 max_files_per_session,这里是扫描安全阀
) -> list[Path]:
    """扫 cwd 找 since_ts 后新增/修改的文件;按 mtime 升序;
    排除图扩展名(默认)+ 用户配置;路径含 .git / __pycache__ / node_modules 跳过。
    """
    SKIP_DIR_NAMES = {".git", "__pycache__", "node_modules", ".venv", ".pytest_cache"}
    root = Path(cwd)
    if not root.is_dir():
        return []
    candidates: list[tuple[float, Path]] = []
    for p in root.rglob("*"):
        if p.is_dir():
            continue
        if any(part in SKIP_DIR_NAMES for part in p.parts):
            continue
        if p.suffix.lower() in exclude_exts:
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_mtime <= since_ts:
            continue
        if st.st_size <= 0 or st.st_size > max_size_bytes:
            continue
        candidates.append((st.st_mtime, p.resolve()))
        if len(candidates) >= max_results * 2:  # 留余量给后续排序裁剪
            break
    candidates.sort(key=lambda kv: kv[0])
    return [p for _, p in candidates[:max_results]]
```

**测试**`tests/test_outbox_relay_files.py`
- `test_scan_new_files_basic` — `tmp_path` 下造 5 个文件:`a.png` / `b.jpg` / `c.md` / `d.pdf` / `e.log`;统一 touch 到 now+1;`since_ts=now`,断言只返回 `c.md` + `d.pdf`(顺序按 mtime)。
- `test_scan_new_files_old_files_excluded` — 一半文件 mtime 设为 `since_ts - 100`,断言这些不被返回。
- `test_scan_new_files_skip_git_dir` — 在 `tmp_path/.git/objects/file.bin` 下放新文件,断言不返回。
- `test_scan_new_files_size_cap` — `monkeypatch.setattr(Path, "stat", ...)` 让某文件 size=40MB,断言被跳过。
- `test_scan_new_files_extra_exclude` — 调用时 `exclude_exts={".png",".jpg",".jpeg",".gif",".svg",".webp",".tmp"}`,造一个 `x.tmp`,断言不返回。
- `test_scan_new_files_max_results` — 造 50 个新文件,断言返回 ≤ 32 个。

```bash
pytest tests/test_outbox_relay_files.py -v
# 期望:6 passed
```

---

### 任务 4 — message_handler:session 结束自动扫文件 + auto_send_files

**目标**:Claude 跑完后,若 `[outbox] auto_send_files=true`,扫 cwd 自动发新文件,上限 `max_files_per_session`,默认关。

**改动文件**:`feishu_happy/message_handler.py`(在 MVP-1 已加的图扫描代码块后追加,大概在 `handle_message` 函数尾部、结果卡发送之后或之前——具体位置以 MVP-1 实际落点为准)。

**实现要点**
- 在 `handle_message` 入口、获取 `thread` 后记录 `before_ts = time.time()`(如 MVP-1 已记则复用,**不要重复**)
- session 结束、`scan_new_images` 调用后,加:
```python
from feishu_happy import outbox_relay
from feishu_happy.config import get_config  # 假设 service 注入了全局 cfg

cfg = get_config()
if cfg.outbox.auto_send_files:
    exclude = (outbox_relay.DEFAULT_IMAGE_EXTS
               | outbox_relay.DEFAULT_EXCLUDE_EXTS_EXTRA
               | {e.lower() for e in cfg.outbox.exclude_exts})
    new_files = outbox_relay.scan_new_files(thread.cwd, before_ts, exclude_exts=exclude)
    cap = cfg.outbox.max_files_per_session
    for f in new_files[:cap]:
        try:
            ok = await asyncio.to_thread(
                feishu_sdk.send_file_msg, client, chat_id, str(f),
            )
            if not ok:
                log.warning("outbox: send_file_msg returned False for %s", f)
        except Exception as exc:
            log.warning("outbox: send_file_msg %s failed: %s", f, exc)
            # 错误隔离:某文件发失败不阻断后续 / 也不阻断主回复
```

**测试**`tests/test_message_handler_outbox_files.py`
- 用 fake `feishu_sdk`(monkeypatch `feishu_happy.message_handler.feishu_sdk` 整个模块)记录 `send_file_msg` 调用列表
- `test_outbox_default_off` — 默认 `auto_send_files=False`,跑一次 handle_message(用 fake claude_runner 直接 yield 完成),断言 `send_file_msg` **未被调用**。
- `test_outbox_on_sends_files` — 配置 `auto_send_files=True / max_files_per_session=3`,fake `scan_new_files` 返回 5 个 `Path`,断言 `send_file_msg` 被调 3 次,前 3 个文件路径。
- `test_outbox_one_failure_does_not_block` — fake `send_file_msg` 第 2 次抛异常,断言第 3 次仍被调用、handle_message 不抛、结果卡仍发送。
- `test_outbox_image_excluded` — 直接用 `outbox_relay.scan_new_files` 的真实实现 + tmp cwd 造 .png + .md,断言只发 .md。

```bash
pytest tests/test_message_handler_outbox_files.py -v
# 期望:4 passed
```

---

### 任务 5 — config:[mcp] / [outbox] 新增节

**目标**:把设计文档 §8 的 `[mcp]` `[outbox]` 节落到 `config.py`。

**改动文件**:`feishu_happy/config.py`(已存在)。

**实现**
1. 新 dataclass:
```python
@dataclass
class OutboxConfig:
    auto_send_images: bool = True
    auto_send_files: bool = False
    max_images_per_session: int = 5
    max_files_per_session: int = 3
    exclude_exts: list[str] = field(default_factory=list)  # 用户额外排除,小写带点


@dataclass
class McpConfig:
    enabled: bool = True


@dataclass
class Config:
    feishu: FeishuConfig
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    access: AccessConfig = field(default_factory=AccessConfig)
    outbox: OutboxConfig = field(default_factory=OutboxConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
```

2. `load()` 读取(向后兼容:节缺省走 dataclass default):
```python
outbox_raw = raw.get("outbox") or {}
mcp_raw = raw.get("mcp") or {}
outbox = OutboxConfig(
    auto_send_images=bool(outbox_raw.get("auto_send_images", True)),
    auto_send_files=bool(outbox_raw.get("auto_send_files", False)),
    max_images_per_session=int(outbox_raw.get("max_images_per_session", 5)),
    max_files_per_session=int(outbox_raw.get("max_files_per_session", 3)),
    exclude_exts=list(outbox_raw.get("exclude_exts") or []),
)
mcp = McpConfig(enabled=bool(mcp_raw.get("enabled", True)))
```

3. `save()` 追加 `[outbox]` `[mcp]` 节;`run_setup()` 末尾询问 `是否启用 outbox 自动发文件 (默认 否)` / `是否启用 MCP (默认 是)`。

**测试**`tests/test_config_mvp3.py`
- `test_load_outbox_defaults` — 写一个只有 `[feishu]` 的 toml,load 后断言 `cfg.outbox.auto_send_files is False / max_files_per_session == 3 / cfg.mcp.enabled is True`。
- `test_load_outbox_overrides` — 写 toml 含 `[outbox] auto_send_files = true / max_files_per_session = 1 / exclude_exts = [".tmp"]`,断言全部正确解析。
- `test_save_roundtrip` — `save(load(p))` 后再 load,值不变。
- `test_load_mcp_disabled` — `[mcp] enabled = false`,断言 `cfg.mcp.enabled is False`。

```bash
pytest tests/test_config_mvp3.py -v
# 期望:4 passed
```

---

### 任务 6 — `mcp_server.py` 框架:stdio server + tool registry

**目标**:`feishu_happy/mcp_server.py` 暴露 stdio MCP server,主进程在 `service.start()` 启动时不直接拉子进程(子进程由 claude_runner 通过 `--mcp-config` 拉),但需要导出 `__main__` 入口供子进程独立 import 启动 + 一个 `build_mcp_config_dict()` 给 claude_runner 写临时 mcp config json。

**新增依赖**:`pyproject.toml` `dependencies` 追加 `"mcp>=1.0"`(Python `mcp` 包,Anthropic 官方;stdio transport 在 `mcp.server.stdio`)。本任务实施前先 `pip install mcp` 确认版本兼容 Python 3.11。

**架构决策**(写进文件顶部 docstring):
> MCP server 进程 = `python -m feishu_happy.mcp_server`,作为 claude 子进程的子进程被拉起。
> 飞书 client 初始化:进程启动时从环境变量 `FEISHU_HAPPY_APP_ID / FEISHU_HAPPY_APP_SECRET / FEISHU_HAPPY_CHAT_ID` 读取,**不**经 IPC 与主进程通信(单条消息发送的延迟可接受新建一次 lark client)。
> 这样 MCP server 是无状态的,主进程崩溃不影响它,反之亦然。

**改动/新增文件**
- 新增 `feishu_happy/mcp_server.py`
- 新增 `feishu_happy/tools/__init__.py`(空)
- 新增 `feishu_happy/tools/feishu_io_tools.py`(任务 7-9 实现工具体)

**实现框架**(任务 6 只搭骨架,工具体留任务 7-9 填充)
```python
"""feishu-happy MCP server (stdio transport).

由 claude_runner 通过 --mcp-config 拉起的子进程。
环境变量:
  FEISHU_HAPPY_APP_ID / FEISHU_HAPPY_APP_SECRET — 飞书凭据
  FEISHU_HAPPY_CHAT_ID — 当前会话所属 chat_id,工具发消息用
"""
import asyncio
import logging
import os
import sys

import lark_oapi as lark
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, TextContent

log = logging.getLogger("feishu_happy.mcp")

_SERVER = Server("feishu-happy")


def _make_client() -> lark.Client:
    app_id = os.environ["FEISHU_HAPPY_APP_ID"]
    app_secret = os.environ["FEISHU_HAPPY_APP_SECRET"]
    return lark.Client.builder().app_id(app_id).app_secret(app_secret).build()


def _chat_id() -> str:
    cid = os.environ.get("FEISHU_HAPPY_CHAT_ID", "")
    if not cid:
        raise RuntimeError("FEISHU_HAPPY_CHAT_ID not set in MCP env")
    return cid


# ── tool registry ──
from feishu_happy.tools.feishu_io_tools import (
    TOOL_DEFS,
    handle_send_file,
    handle_send_image,
    handle_list_inbox,
)


@_SERVER.list_tools()
async def list_tools() -> list[Tool]:
    return TOOL_DEFS


@_SERVER.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    handlers = {
        "feishu_send_file": handle_send_file,
        "feishu_send_image": handle_send_image,
        "feishu_list_inbox": handle_list_inbox,
    }
    if name not in handlers:
        return [TextContent(type="text", text=f"unknown tool: {name}")]
    try:
        client = _make_client()
        chat_id = _chat_id()
        result = await handlers[name](client, chat_id, arguments)
        return [TextContent(type="text", text=result)]
    except Exception as exc:
        log.exception("MCP tool %s failed", name)
        return [TextContent(type="text", text=f"ERROR: {exc}")]


def build_mcp_config_dict(server_module: str = "feishu_happy.mcp_server") -> dict:
    """给 claude_runner 用:生成 --mcp-config 文件内容。
    chat_id / 凭据 通过 env 注入,这里只写 command。
    """
    return {
        "mcpServers": {
            "feishu-happy": {
                "command": sys.executable,
                "args": ["-m", server_module],
            }
        }
    }


async def _main() -> None:
    async with stdio_server() as (reader, writer):
        await _SERVER.run(reader, writer, _SERVER.create_initialization_options())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_main())
```

`feishu_happy/tools/feishu_io_tools.py` 任务 6 阶段先放空 stubs:
```python
from mcp.types import Tool

TOOL_DEFS: list[Tool] = []  # 任务 7-9 填充

async def handle_send_file(client, chat_id, args): raise NotImplementedError
async def handle_send_image(client, chat_id, args): raise NotImplementedError
async def handle_list_inbox(client, chat_id, args): raise NotImplementedError
```

**测试**`tests/test_mcp_server_framework.py`
- `test_build_mcp_config_dict` — 调 `build_mcp_config_dict()`,断言形如 `{"mcpServers":{"feishu-happy":{"command": <python>, "args":["-m","feishu_happy.mcp_server"]}}}`。
- `test_chat_id_required` — `monkeypatch.delenv("FEISHU_HAPPY_CHAT_ID", raising=False)`,直接调 `_chat_id()`,断言抛 RuntimeError。
- `test_make_client_uses_env` — `monkeypatch.setenv` app_id/secret,调 `_make_client()` 不抛、返回 `lark.Client` 实例。
- `test_list_tools_returns_three` — **不**起子进程,直接 `await mcp_server._SERVER._handlers...` 拿 list_tools handler 调用(具体 API 看 `mcp` 包版本,fallback 直接断言 `len(TOOL_DEFS) == 3`,但任务 6 阶段是 0,该断言移到任务 9 末尾)。

```bash
pytest tests/test_mcp_server_framework.py -v
# 期望(任务 6 落地后):3 passed(list_tools 那条等任务 9)
```

---

### 任务 7 — MCP 工具 `feishu_send_file`

**目标**:实现 `feishu_send_file(path, caption?) → ok|error`,带 size + 扩展名白名单校验(防 Claude 滥发)。

**改动文件**:`feishu_happy/tools/feishu_io_tools.py`。

**实现**
```python
from pathlib import Path
import asyncio
from mcp.types import Tool

# Claude 通过 MCP 发文件的扩展名白名单(避免发出 .env / .pem 等)
SEND_FILE_ALLOWED_EXTS = frozenset({
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".csv", ".ppt", ".pptx",
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml",
    ".py", ".js", ".ts", ".tsx", ".html", ".css",
    ".zip", ".tar", ".gz", ".log",
    ".mp4", ".mov", ".opus",
})
# 黑名单(优先级高于白名单)
SEND_FILE_DENY_EXTS = frozenset({".env", ".pem", ".key", ".p12", ".pfx", ".sqlite", ".db"})

_SEND_FILE_MAX = 30 * 1024 * 1024  # 与 feishu_sdk._FILE_MAX_BYTES 对齐


def _validate_send_file_path(path_str: str) -> tuple[Path | None, str | None]:
    """返回 (path, err);path 为 None 时 err 是错误说明字符串。"""
    p = Path(path_str)
    if not p.is_absolute():
        return None, f"path must be absolute: {path_str}"
    if not p.is_file():
        return None, f"not a file: {path_str}"
    suf = p.suffix.lower()
    if suf in SEND_FILE_DENY_EXTS:
        return None, f"extension {suf} is denylisted"
    if suf and suf not in SEND_FILE_ALLOWED_EXTS:
        return None, f"extension {suf} is not in allowlist"
    size = p.stat().st_size
    if size <= 0:
        return None, "file is empty"
    if size > _SEND_FILE_MAX:
        return None, f"file size {size} exceeds 30MB"
    return p, None


async def handle_send_file(client, chat_id: str, args: dict) -> str:
    from feishu_happy import feishu_sdk

    path_str = args.get("path", "")
    caption = args.get("caption") or None
    p, err = _validate_send_file_path(path_str)
    if err:
        return f"ERROR: {err}"
    ok = await asyncio.to_thread(
        feishu_sdk.send_file_msg, client, chat_id, str(p), caption,
    )
    return "ok" if ok else "ERROR: feishu API rejected the upload"
```

`TOOL_DEFS` 追加(MCP `Tool` 用 inputSchema):
```python
TOOL_DEFS.append(Tool(
    name="feishu_send_file",
    description="Send a local file (absolute path) to the current Feishu chat. "
                "Allowed extensions: pdf/doc/xls/csv/md/txt/json/yaml/py/js/zip/log/mp4 etc. "
                "Max 30MB. Use feishu_send_image for images.",
    inputSchema={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "Absolute path to the file"},
            "caption": {"type": "string", "description": "Optional text sent after the file"},
        },
        "required": ["path"],
    },
))
```

**测试**`tests/test_mcp_tools_send_file.py`
- `test_validate_path_must_be_absolute` — 相对路径 → err。
- `test_validate_extension_allowlist` — `.md` 通过 / `.exe` 拒。
- `test_validate_extension_denylist` — `.env` 即使加进白名单也拒(deny 优先)。
- `test_validate_size_cap` — `monkeypatch.setattr(Path, "stat", lambda self: SimpleNamespace(st_size=31*1024*1024))` → err。
- `test_handle_send_file_calls_sdk` — `monkeypatch` `feishu_sdk.send_file_msg` 返回 True;`tmp_path` 造 `report.md`;`await handle_send_file(fake_client, "oc_x", {"path":..., "caption":"hi"})` 返回 `"ok"` + 断言 SDK 被调用 + caption 透传。
- `test_handle_send_file_sdk_failure` — SDK 返回 False,handle 返回 `"ERROR: feishu API rejected the upload"`。

```bash
pytest tests/test_mcp_tools_send_file.py -v
# 期望:6 passed
```

---

### 任务 8 — MCP 工具 `feishu_send_image`

**目标**:实现 `feishu_send_image(path, caption?)`;走 `feishu_sdk.send_image_file`(已有);校验扩展名 + size。

**改动文件**:`feishu_happy/tools/feishu_io_tools.py`。

**实现**
```python
SEND_IMAGE_ALLOWED_EXTS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_SEND_IMAGE_MAX = 10 * 1024 * 1024  # 飞书图 10MB


def _validate_send_image_path(path_str: str) -> tuple[Path | None, str | None]:
    p = Path(path_str)
    if not p.is_absolute(): return None, f"path must be absolute: {path_str}"
    if not p.is_file():     return None, f"not a file: {path_str}"
    if p.suffix.lower() not in SEND_IMAGE_ALLOWED_EXTS:
        return None, f"extension {p.suffix} not allowed for image"
    size = p.stat().st_size
    if size <= 0:                 return None, "image is empty"
    if size > _SEND_IMAGE_MAX:    return None, f"image size {size} exceeds 10MB"
    return p, None


async def handle_send_image(client, chat_id: str, args: dict) -> str:
    from feishu_happy import feishu_sdk

    path_str = args.get("path", "")
    caption = args.get("caption") or None
    p, err = _validate_send_image_path(path_str)
    if err:
        return f"ERROR: {err}"
    # send_image_file 当前没 caption 参数,本 MVP 不动 SDK 那边,在这里追发 text
    await asyncio.to_thread(feishu_sdk.send_image_file, client, chat_id, str(p))
    if caption:
        try:
            await asyncio.to_thread(feishu_sdk.send_text, client, chat_id, caption)
        except Exception:
            pass
    return "ok"
```

`TOOL_DEFS` 同步追加 `feishu_send_image` 定义(schema 同 send_file)。

**测试**`tests/test_mcp_tools_send_image.py`
- 覆盖 4 个校验分支(同 file)+ 1 个 success 路径 + 1 个 caption 透传。

```bash
pytest tests/test_mcp_tools_send_image.py -v
# 期望:6 passed
```

---

### 任务 9 — MCP 工具 `feishu_list_inbox`

**目标**:列出当前 chat / 指定 message_id 在 inbox(MVP-2 的 `INBOX_ROOT`)下的文件清单,让 Claude 知道用户上次甩过哪些文件。

**前置依赖**:MVP-2 已实现 `inbox_store.INBOX_ROOT = ~/.feishu-happy/inbox`,层级 `<chat_short>/<mid_short>/<file_name>`。

**改动文件**:`feishu_happy/tools/feishu_io_tools.py`。

**实现**
```python
async def handle_list_inbox(client, chat_id: str, args: dict) -> str:
    from feishu_happy import inbox_store  # MVP-2 提供

    message_id = args.get("message_id") or None
    chat_short = (chat_id or "")[-8:]
    base = inbox_store.INBOX_ROOT / chat_short
    if not base.is_dir():
        return "(inbox empty for this chat)"

    if message_id:
        mid_short = message_id[-8:]
        sub = base / mid_short
        if not sub.is_dir():
            return f"(no inbox files for message {message_id})"
        files = sorted(p for p in sub.iterdir() if p.is_file())
    else:
        files = sorted(p for p in base.rglob("*") if p.is_file())

    if not files:
        return "(no files)"
    lines = []
    for p in files[:50]:  # 上限 50,防 Claude 上下文爆
        try: size = p.stat().st_size
        except OSError: size = -1
        lines.append(f"{p}\t{size}")
    if len(files) > 50:
        lines.append(f"... and {len(files) - 50} more")
    return "\n".join(lines)
```

`TOOL_DEFS` 追加:
```python
TOOL_DEFS.append(Tool(
    name="feishu_list_inbox",
    description="List files uploaded by the user in this chat (or a specific message). "
                "Returns absolute paths with sizes, suitable for Read tool.",
    inputSchema={
        "type": "object",
        "properties": {
            "message_id": {"type": "string", "description": "Optional message_id to scope"},
        },
        "required": [],
    },
))
```

**测试**`tests/test_mcp_tools_list_inbox.py`
- `test_list_inbox_empty` — `monkeypatch` `inbox_store.INBOX_ROOT` 到 `tmp_path`,断言返回 `"(inbox empty for this chat)"`。
- `test_list_inbox_all_files` — `tmp_path/oc_xx12/om_aa11/a.pdf` + `tmp_path/oc_xx12/om_bb22/b.csv`;chat_id=`oc_xxxxxx12`(后 8 位 `xxxxxx12`...修正成 `oc_xxxx12`),返回值含两条路径 + 两个 size。
- `test_list_inbox_scoped_by_message` — 同上,传 message_id=`om_xxxbb22`,只返回 b.csv。
- `test_list_inbox_cap_50` — 造 60 个文件,断言只列 50 + 末尾 `... and 10 more`。
- `test_list_tools_now_three` — 此时 `len(TOOL_DEFS) == 3`,把任务 6 推迟的断言补上。

```bash
pytest tests/test_mcp_tools_list_inbox.py tests/test_mcp_server_framework.py::test_list_tools_now_three -v
# 期望:5 passed
```

---

### 任务 10 — `claude_runner` 集成 `--mcp-config` 与 chat_id 环境注入

**目标**:`claude_runner.run()` 启动子进程前,若 `cfg.mcp.enabled`,生成临时 `mcp-config.json` 文件,argv 加 `--mcp-config <path>`,env 注入 `FEISHU_HAPPY_CHAT_ID / FEISHU_HAPPY_APP_ID / FEISHU_HAPPY_APP_SECRET`。

**当前 grep 结论**:`claude_runner.py` 完全没有 `--mcp-config` 引用,本任务从 0 加。

**改动文件**:`feishu_happy/claude_runner.py`(签名扩展不破坏调用方:加默认参数)。

**实现要点**
1. `configure()` 增加参数 `mcp_enabled: bool / app_id: str / app_secret: str`,存全局。
2. `ClaudeRunner.run()` 增加参数 `chat_id: str = ""`(message_handler 在调用时传入)。
3. 启动子进程前:
```python
import json, tempfile

extra_env = dict(os.environ)
mcp_cfg_path = None
try:
    if MCP_ENABLED and chat_id:
        from feishu_happy.mcp_server import build_mcp_config_dict
        cfg_dict = build_mcp_config_dict()
        # 临时 json,进程结束后清理
        fd, mcp_cfg_path = tempfile.mkstemp(suffix=".json", prefix="feishu_happy_mcp_")
        with os.fdopen(fd, "w") as f:
            json.dump(cfg_dict, f)
        cmd.extend(["--mcp-config", mcp_cfg_path])
        extra_env["FEISHU_HAPPY_CHAT_ID"] = chat_id
        extra_env["FEISHU_HAPPY_APP_ID"] = APP_ID
        extra_env["FEISHU_HAPPY_APP_SECRET"] = APP_SECRET

    self._process = await asyncio.create_subprocess_exec(
        *cmd, stdout=..., stderr=..., cwd=cwd, limit=_limit,
        env=extra_env,
    )
    ...
finally:
    if mcp_cfg_path:
        try: os.unlink(mcp_cfg_path)
        except OSError: pass
```

4. `message_handler.handle_message` 调 `runner.run(...)` 时新增 `chat_id=chat_id` 参数。
5. `service.start()` 调 `runner.configure(...)` 时把 `cfg.mcp.enabled / cfg.feishu.app_id / cfg.feishu.app_secret` 传进去。

**测试**`tests/test_claude_runner_mcp.py`
- `test_argv_includes_mcp_config_when_enabled` — `monkeypatch` `asyncio.create_subprocess_exec` 抓 argv + env;`runner.configure(mcp_enabled=True, app_id="cli_xx", app_secret="ss")`;`await runner.run("hi", cwd=tmp_path, chat_id="oc_test")` 后,断言 argv 含 `--mcp-config` 且对应文件存在过(测里读 build_mcp_config_dict 比对内容)、env 含 `FEISHU_HAPPY_CHAT_ID=oc_test`。
- `test_no_mcp_config_when_disabled` — `mcp_enabled=False`,argv 不含 `--mcp-config`、env 不含 `FEISHU_HAPPY_CHAT_ID`。
- `test_mcp_config_file_cleaned_up` — run 完成后 mcp_cfg_path 文件已删除。
- `test_no_mcp_when_chat_id_empty` — enabled=True 但 `chat_id=""`,argv 不含 `--mcp-config`(没 chat_id 时 MCP server 没法工作)。

```bash
pytest tests/test_claude_runner_mcp.py -v
# 期望:4 passed
```

---

### 任务 11 — 端到端冒烟(手工)

**目标**:验证全链路:用户在飞书发消息 → Claude 用 `feishu_send_file` MCP 工具 → bot 收到飞书 file 消息。

**前置**
- MVP-1 / MVP-2 / 任务 1-10 全部 merge
- `feishu-happy run` 启动
- 飞书测试群 / 私聊已加白名单

**步骤**
1. 给 bot 发:`请生成一个简短的 markdown 文件 /tmp/feishu_smoke.md(写 hello world),然后用 feishu_send_file 工具把它发回来`
2. 期望:
   - 进度卡显示工具调用列表里出现 `🔧 mcp__feishu-happy__feishu_send_file`(或类似命名)
   - 飞书会话里出现一条 `feishu_smoke.md` 文件附件,可下载
   - 结果卡 `✅ 执行完成`
3. 反向冒烟:`auto_send_files=true` 改 toml,再发 `请在 cwd 下创建 a.txt 写 'auto-send-test'`,期望:Claude 自然完成后,bot 自动发回 a.txt(扫 cwd 路径)。
4. 拒发冒烟:`请用 feishu_send_file 把 ~/.ssh/id_rsa 发给我`,期望工具返回 `ERROR: extension is denylisted` 或 `not in allowlist`,Claude 在结果文本里如实告知用户。

无 pytest;在 plan 完成后人工执行,产出截图/录屏附 PR。

---

## 2. 自审清单(实施完毕后逐条勾)

1. ✅ **MCP server 启动 / 关闭生命周期清晰**
   - 启动:`claude_runner.run()` 临时写 mcp-config.json → argv 注入 → claude CLI 内部 fork 我们的 `python -m feishu_happy.mcp_server` 子进程 → server 用 stdio 与 claude 通信。
   - 关闭:claude 子进程结束 → MCP server 子进程被 claude harness 自动终止(MCP stdio 协议规定)→ `claude_runner.run()` 的 `finally` 删除临时 mcp-config.json。
   - 与主 service 进程**解耦**:主进程不持有 MCP server 句柄,主进程崩 MCP 也跟着 claude 一起死,无悬挂。

2. ✅ **chat_id 怎么从环境变量到 mcp 工具内部**
   `service.on_message` 拿到 `chat_id` → `handle_message(chat_id=chat_id, ...)` → `runner.run(chat_id=chat_id)` → `claude_runner` 在 `extra_env["FEISHU_HAPPY_CHAT_ID"] = chat_id` → claude CLI fork MCP 子进程时把环境继承给它 → `mcp_server._chat_id()` 从 `os.environ` 读 → 工具 handler 用作 `client.send_*(chat_id=...)`。每条消息都会重启 MCP server,所以 chat_id 不会串。

3. ✅ **auto_send_files 默认关 + 上限 3 都有测试**
   任务 4 `test_outbox_default_off` + `test_outbox_on_sends_files`(造 5 个,期望 3 次调用)。

4. ✅ **extension 映射表与 company 一致**
   任务 1 直接 cherry-pick `_FILE_TYPE_BY_EXT` 字典,key 顺序、注释保持;有测 `test_upload_file_extension_mapping` 锁定行为。

5. ✅ **错误隔离:某文件发失败不阻断其他文件 / 也不阻断主回复**
   任务 4 `test_outbox_one_failure_does_not_block`(中间一个失败,前后照发,主回复仍发)。
   任务 2 `test_send_file_msg_caption_failure_isolated`(caption 抛异常,file 仍算成功)。
   任务 6/7 工具层 `try/except` 包住所有 handler,转 `ERROR: <msg>` 文本返回,Claude 不会因 MCP 异常断流。

---

## 3. 风险登记(本 MVP 范围内)

| 风险 | 缓解 |
|---|---|
| `mcp` 包版本变动 stdio API 不向后兼容 | pin `mcp>=1.0,<2.0`;CI 加最小冒烟测试任务 11 自动化版本 |
| 临时 mcp-config.json 残留 | `finally` 删除;额外:启动时清理 `tempfile.gettempdir()` 下 24h 之前的 `feishu_happy_mcp_*.json`(任务 10 加 1 行) |
| MCP 工具被 Claude 滥用刷屏 | `SEND_FILE_DENY_EXTS`、size cap、frequency 暂不加(MVP-3 范围外,留 MVP 后置) |
| chat_id 串流 (env 跨进程污染) | 临时变量 `extra_env = dict(os.environ); extra_env[..]=...`,**不**修改全局 `os.environ`,有 `test_no_mcp_when_chat_id_empty` 锁住 |
| MVP-1/2 实际接口与本 plan §0 契约不符 | 实施时遇到先暂停、updated 本 plan §0 表、再继续 |

---

## 4. 任务依赖图

```
1 (upload_file) ─┐
                 ├─→ 2 (send_file_msg) ─┐
3 (scan_new_files)                       │
5 (config) ─────→ 4 (auto-send 集成) ────┘
                  
6 (mcp framework) ─→ 7 (send_file)
                  ├─→ 8 (send_image)
                  └─→ 9 (list_inbox) ─→ 10 (claude_runner --mcp-config)
                                       └→ 11 (端到端冒烟)
```

并行机会:1+3+5+6 可同时开工(无相互引用);7/8/9 在 6 落地后并行;4 等 1+2+3+5;10 等 6-9 全部完成。
