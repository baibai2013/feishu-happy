# MVP-2: 飞书文件接收 实施 plan

> 配套设计：[doc/design/2026-05-21-feishu-io-and-scheduler-v1.md](../design/2026-05-21-feishu-io-and-scheduler-v1.md) §5.1-5.3

**Goal:** 让 feishu-happy 能接收飞书上传的 file 类型消息,落盘到 inbox 并把路径 / 文本 inline 注入 Claude prompt。

**Architecture:** 在 `service.py` 的 `msg_type` 分发分支补 `file` 通道,同时把 `post` 中混排和 quote/parent 中的 file 元素归一化收集;新建 `inbox_store.py` 统一负责落盘到 `~/.feishu-happy/inbox/<chat_short>/<mid_short>/<name>`、文本类小文件 inline 进 prompt 片段、后台 GC（7 天 + 1 GB LRU）;`feishu_sdk` 补 `download_file_resource()`;`message_handler.handle_message` 增加 `file_paths` 入参,在 prompt 头部拼"请用 Read 工具读这些文件"提示后再发给 Claude。

**Tech Stack:** Python 3.11+、lark-oapi、pytest、asyncio

---

## Task 1 — 配置：`[inbox]` 节读取

**目标:** 在 `feishu_happy/config.py` 增加 `InboxConfig` 数据类,支持 `root / inline_text_limit_kb / gc_max_age_days / gc_max_total_gb` 四个字段及默认值;`load()` 从 toml `[inbox]` 节读取,缺省用默认值;`save()` 写出该节。

**步骤:**
1. 在 `config.py` 顶部加 `@dataclass class InboxConfig`,字段 + 默认值见设计 §8:
   - `root: str = "~/.feishu-happy/inbox"`
   - `inline_text_limit_kb: int = 8`
   - `gc_max_age_days: int = 7`
   - `gc_max_total_gb: int = 1`
   - 提供 `expanded_root() -> Path`(对 root 调 `Path(...).expanduser()`)
2. 在 `Config` 数据类加 `inbox: InboxConfig = field(default_factory=InboxConfig)`
3. `load()` 中读 `raw.get("inbox") or {}`,显式 `int(...)`/`str(...)` 强转,不存在时全用默认
4. `save()` 在末尾追加 `[inbox]` 节四行
5. 写测试 `tests/feishu_happy/test_config_inbox.py`:
   - `test_inbox_default`: 写一份只含 `[feishu]` 的 toml,`load()` 后 `cfg.inbox.inline_text_limit_kb == 8`、`cfg.inbox.gc_max_age_days == 7`
   - `test_inbox_override`: 写 `[inbox]` 段把 `inline_text_limit_kb = 16`,`load()` 后值为 16
   - `test_inbox_round_trip`: `save()` 一份默认 cfg → `load()` 回来值不变
   - `test_inbox_root_expanded`: `expanded_root()` 把 `~` 展开为绝对路径,且不含 `~` 字符

**验证:**
```bash
pytest tests/feishu_happy/test_config_inbox.py -v
```
期望: 4 个 case 全部 PASS;关键断言 `cfg.inbox.inline_text_limit_kb == 8`/`16`、`expanded_root().is_absolute()`。

---

## Task 2 — `feishu_sdk.download_file_resource()`

**目标:** 在 `feishu_happy/feishu_sdk.py` 补 `download_file_resource(client, message_id, file_key, save_path) -> bool`,签名/行为与 company `feishu/sender.py:717` 完全一致——用 `GetMessageResourceRequest` 走 `type="file"`,把 `resp.file.read()` 写到 `save_path`,父目录不存在自动 mkdir。

**步骤:**
1. 在 `feishu_sdk.py` `download_image()` 之后加 `download_file_resource()`(参考 company sender.py 717-743)
2. 父目录 `Path(save_path).parent.mkdir(parents=True, exist_ok=True)`
3. `resp.success() == False` 或 `resp.file is None` 都返回 `False`,error 日志包含 `resp.code / resp.msg`
4. `try/except Exception` 包裹 IO,异常路径返回 `False` 并打 warning,不让上层崩
5. 写测试 `tests/feishu_happy/test_feishu_sdk_download_file.py`:
   - `test_download_success`(monkeypatch): 构造 fake `client.im.v1.message_resource.get` 返回 `success=True`、`file=BytesIO(b"hello")`,断言 `save_path.read_bytes() == b"hello"` 且函数返回 `True`
   - `test_download_failure_returns_false`: fake resp `success=False, code=404`,函数返回 `False`,文件未被创建
   - `test_download_creates_parent_dir`: `save_path` 用 `tmp_path / "a" / "b" / "f.pdf"`,父目录自动创建
   - `test_download_exception_caught`: fake `client.im.v1.message_resource.get` 抛 `RuntimeError`,函数返回 `False` 且不传播

**验证:**
```bash
pytest tests/feishu_happy/test_feishu_sdk_download_file.py -v
```
期望: 4 个 case 全 PASS;`tmp_path` 下的二进制内容字节级一致。

---

## Task 3 — `inbox_store.ingest_file()` 基础落盘

**目标:** 新建 `feishu_happy/inbox_store.py`,实现 `ingest_file(client, message_id, chat_id, file_meta) -> tuple[Path, str]`,只做"下载 + 返回路径 + 基本 prompt 片段(无 inline)"。`INBOX_ROOT` 走 module-level 变量,默认 `Path.home() / ".feishu-happy" / "inbox"`,但暴露 `set_inbox_root(path: Path)` 让 service.start() 注入配置 + 测试覆盖。

**步骤:**
1. 创建 `feishu_happy/inbox_store.py`,顶部:
   ```python
   INBOX_ROOT: Path = Path.home() / ".feishu-happy" / "inbox"
   INLINE_LIMIT_BYTES: int = 8 * 1024
   GC_MAX_AGE_DAYS: int = 7
   GC_MAX_TOTAL_BYTES: int = 1 * 1024 * 1024 * 1024
   ```
2. `def configure(*, root: Path, inline_text_limit_kb: int, gc_max_age_days: int, gc_max_total_gb: int)`(覆盖以上 module 变量,供 service.start() 用)
3. `def ingest_file(client, message_id, chat_id, file_meta) -> tuple[Path | None, str]`:
   - 解析 `file_meta`(已经是 dict): 取 `file_key / file_name / file_size`
   - `chat_short = (chat_id or "")[-8:]`,`mid_short = (message_id or "")[-8:]`
   - `save_path = INBOX_ROOT / chat_short / mid_short / file_name`
   - 父目录 `mkdir(parents=True, exist_ok=True)`
   - 调 `download_file_resource()`,失败返回 `(None, "")`
   - 成功后构造基本 prompt 片段:
     ```
     【附带文件】<name> (大小 N bytes)
     绝对路径: <abs>
     如需查看完整内容,请用 Read 工具读这个绝对路径。
     ```
   - 返回 `(save_path, prompt_snippet)`
4. 文本 inline 在 Task 4 加,本任务只走"无 inline"路径
5. 写测试 `tests/feishu_happy/test_inbox_store_basic.py`:
   - 公共 `monkeypatch.setattr(inbox_store, "INBOX_ROOT", tmp_path)` 兜住所有写入
   - `test_ingest_writes_to_inbox`: monkeypatch `download_file_resource` 写一个 `b"hi"`,断言落盘到 `tmp_path / chat_short / mid_short / "hi.bin"`,prompt 片段含 "绝对路径"
   - `test_ingest_returns_none_on_download_fail`: download_file_resource 返回 `False`,函数返回 `(None, "")`
   - `test_ingest_chinese_filename`: `file_name = "月报.pdf"`,落盘路径与 prompt 都包含原中文名,无 mojibake
   - `test_ingest_filename_with_spaces`: `file_name = "my report 2026.csv"`,路径中含空格不被转义,`Path.exists()` True

**验证:**
```bash
pytest tests/feishu_happy/test_inbox_store_basic.py -v
```
期望: 4 个 case 全 PASS;断言 `save_path.parent.name == mid_short` 且 `save_path.parent.parent.name == chat_short`。

---

## Task 4 — `ingest_file()` 文本类 inline + 截断

**目标:** 给 `ingest_file()` 加 inline 文本逻辑——扩展名命中白名单 + 文件 ≤ `INLINE_LIMIT_BYTES * 4`(32KB)时,UTF-8 解码读出,> `INLINE_LIMIT_BYTES`(8KB) 截断中部加省略提示,拼到 prompt 片段尾部。

**步骤:**
1. 在 `inbox_store.py` 加常量:
   ```python
   TEXT_EXTS = {
       ".txt",".md",".py",".js",".ts",".tsx",".jsx",".go",".rs",
       ".java",".kt",".c",".cpp",".h",".hpp",
       ".sh",".bash",".sql",".html",".css",".xml",".csv",
       ".json",".yaml",".yml",".toml",".ini",".conf",".log",
       ".env.example",
   }
   ```
2. 在 `ingest_file()` 落盘成功之后,落盘失败已 return,所以这里直接判断 `save_path.suffix.lower() in TEXT_EXTS`
3. 文件 size 用 `save_path.stat().st_size`(避免信任 file_meta);`0 < size <= INLINE_LIMIT_BYTES * 4` 才尝试 inline
4. 读 + 截断:
   - `txt = save_path.read_text(encoding="utf-8", errors="replace")`
   - `if len(txt.encode("utf-8")) > INLINE_LIMIT_BYTES: txt = txt[:INLINE_LIMIT_BYTES // 2] + "\n…(截断,完整请用 Read 工具读)"`
   - 失败 `try/except Exception` 静默(inline 失败不影响主流程)
5. prompt 片段尾部追加 `\n\n【文件内容】\n```\n{txt}\n```\n`
6. 写测试 `tests/feishu_happy/test_inbox_store_inline.py`:
   - `test_inline_small_text_full`: 落 `.py` 200 字节,prompt 含 `【文件内容】` 且包含完整正文
   - `test_inline_large_text_truncated`: 落 `.md` 16KB,prompt 含 `(截断,完整请用 Read 工具读)`,inline 字节数 ≈ 8KB
   - `test_inline_binary_skipped`: 落 `.bin` 100B 二进制,prompt **不含** `【文件内容】`
   - `test_inline_unknown_ext_skipped`: 落 `.xyz` 100B 文本,prompt 不含 `【文件内容】`
   - `test_inline_too_big_for_text_ext`: 落 `.log` 50KB(> 32KB 上限),prompt 不含 `【文件内容】`(因为超过 read 上限)
   - `test_inline_chinese_content`: 落 `.txt` UTF-8 中文 "你好世界",prompt 包含 "你好世界"

**验证:**
```bash
pytest tests/feishu_happy/test_inbox_store_inline.py -v
```
期望: 6 个 case 全 PASS;`b"\xff\xfe..."` 这类二进制内容不会被嵌入 prompt。

---

## Task 5 — `ingest_file()` 幂等 (同 message_id 不重复下载)

**目标:** 落盘前 `if save_path.exists(): skip download`;同 chat + 同 message_id + 同 file_name 第二次调用 `ingest_file()` 不再 invoke `download_file_resource`,但仍返回相同 `(path, prompt)` 元组。

**步骤:**
1. 在 `ingest_file()` 落盘步骤改为 `if not save_path.exists(): ok = download_file_resource(...)`,`save_path.exists()` 时 `ok = True` 直接进 inline 阶段
2. 注意:文件名相同但 message_id 不同 → 路径不同 → 仍下载
3. 写测试 `tests/feishu_happy/test_inbox_store_idempotent.py`:
   - `test_repeat_ingest_same_mid_skips_download`:
     - 准备 `download_calls = []`,monkeypatch `download_file_resource` 让它写一次文件并记账
     - 第 1 次 ingest → `len(download_calls) == 1`,`save_path.read_bytes() == b"v1"`
     - 第 2 次 ingest → `len(download_calls) == 1`(没增加),返回的 `path` 与第一次一致,`prompt` 也一致
   - `test_different_mid_redownloads`:
     - mid="A...111" + mid="B...222" 同 file_name,monkeypatch 计数,期望两次都被调用
     - 路径 mid_short 末 8 位不同,所以是两个文件

**验证:**
```bash
pytest tests/feishu_happy/test_inbox_store_idempotent.py -v
```
期望: 2 个 case 全 PASS;关键断言 `len(download_calls) == 1` 在重复 ingest 后。

---

## Task 6 — `service.py`: `msg_type == "file"` 分支 + 失败回退卡片

**目标:** 在 `feishu_happy/service.py:_on_message_inner` 已有 `text/image/post` 分支后、`else: return` 前,新增 `elif msg_type == "file"`。新增内部 helper `_ingest_files(client, msg, chat_id) -> tuple[str, list[Path]]`,返回 `(prompt_附加文本, 落盘路径列表)`。下载失败立刻回 `❌ 文件下载失败` 卡片,不进 `handle_message`。

**步骤:**
1. 在 `service.py` 顶部 import: `from feishu_happy import inbox_store`
2. 新增 helper:
   ```python
   def _ingest_files(client, msg, chat_id, message_id) -> tuple[str, list[Path]]:
       """从 file 消息 content 解析 file_meta → ingest;返回 (prompt 片段拼接, 路径 list)。
       任一文件失败 → 返回 ("", []) 让上层走错误卡片。
       """
   ```
3. 解析 `msg.content` JSON 拿 `file_key/file_name/file_size`,组成 `file_meta` dict;调 `inbox_store.ingest_file(client, message_id, chat_id, file_meta)`
4. 任一返回 `(None, "")` → 整体 `return ("", [])`
5. 在 `_on_message_inner` 加分支:
   ```python
   elif msg_type == "file":
       prompt_extra, file_paths = _ingest_files(_client, msg, chat_id, message_id)
       if not file_paths:
           reply_rich_card(_client, message_id,
               "❌ 文件下载失败", "请重发或检查机器人权限。", "red")
           return
       text = (text or "") + "\n\n" + prompt_extra if text else prompt_extra
       # 注意:file 消息本身没有用户文字,text 可能为空,handle_message 会接收空 text + file_paths
   ```
6. 在 `_on_message_inner` 末尾 `asyncio.run_coroutine_threadsafe(handle_message(..., file_paths=file_paths))` 调用方加新 kwarg(由 Task 9 接住);**本任务**先在 service 端就地传 `file_paths=file_paths or []`
7. 写测试 `tests/feishu_happy/test_service_file_branch.py`:
   - 用 `lark.Client` mock 替换 `_client`(monkeypatch service._client = MagicMock())
   - 构造 fake `P2ImMessageReceiveV1` 的最小子集:`msg.message_type = "file"`、`msg.content = json.dumps({...})`、`chat_type/chat_id/message_id/sender_id` 等
   - `test_file_branch_calls_ingest_and_dispatches`:
     - monkeypatch `inbox_store.ingest_file` 返回 `(tmp_path/"a.py", "【附带文件】a.py ...")`
     - monkeypatch `service._get_loop` 返回 mock loop,断言 `run_coroutine_threadsafe` 被调用,且 `handle_message` 入参 `file_paths` 含此路径
   - `test_file_branch_download_fail_replies_card`:
     - monkeypatch `inbox_store.ingest_file` 返回 `(None, "")`
     - monkeypatch `reply_rich_card` 收集调用
     - 期望 `handle_message` 不被调度 + `reply_rich_card` 被调一次,卡片 title 含 "❌"

**验证:**
```bash
pytest tests/feishu_happy/test_service_file_branch.py -v
```
期望: 2 个 case 全 PASS;失败路径的 `run_coroutine_threadsafe` mock 不被触发。

---

## Task 7 — `service.py`: `post` 中混排 file_key 解析

**目标:** 当前 `post` 分支只识别 `tag=text/img/quote`,新增 `tag=file` 元素枚举(飞书富文本 paragraph 里 file 元素含 `file_key/file_name/file_size`),通过 `_ingest_files` 同一管道处理。多个 file 元素全部落盘后再放行。

**步骤:**
1. 在 `_on_message_inner` 的 `msg_type == "post"` 分支里,新增 `post_file_metas: list[dict]`
2. 遍历 paragraphs / elements 时,`elem.get("tag") == "file"` → `post_file_metas.append({"file_key":..., "file_name":..., "file_size":...})`
3. post 分支末尾(在 quote 处理之后、`if not text and not image_bytes: return` 之前)调:
   ```python
   if post_file_metas:
       prompt_extra, post_file_paths = _ingest_post_files(
           _client, message_id, chat_id, post_file_metas,
       )
       if post_file_metas and not post_file_paths:
           reply_rich_card(...,"❌ 文件下载失败",...,"red"); return
       text = (text + "\n\n" + prompt_extra) if text else prompt_extra
       file_paths.extend(post_file_paths)
   ```
4. 把 `_ingest_files` 抽出共用的 `_ingest_metas(client, message_id, chat_id, metas)` 内部 helper,`_ingest_files` 是它在 `msg_type == "file"` 时的单元素 wrapper,`_ingest_post_files` 是 `post` 多元素 wrapper(都返回 `(prompt_拼接, list[Path])`)
5. 注意:这一步 `file_paths` 变量需要在分支头初始化为 `[]`(image / text 分支不动它)
6. 写测试 `tests/feishu_happy/test_service_post_file.py`:
   - `test_post_with_two_files`:
     - 构造 post content `{"content":[[{"tag":"text","text":"看一下"},{"tag":"file","file_key":"k1","file_name":"a.py"},{"tag":"file","file_key":"k2","file_name":"b.csv"}]]}`
     - monkeypatch `inbox_store.ingest_file`(被 `_ingest_metas` 间接调) 让两次都成功
     - 断言 `handle_message` 入参 `file_paths` 长度 2,`text` 内含两段 "【附带文件】"
   - `test_post_text_only_unchanged`:
     - paragraphs 里只有 text,`file_paths == []`,流程同既有 post 行为
   - `test_post_file_only_no_text`:
     - paragraphs 里只有 1 个 file,无文字,期望仍调度 `handle_message`(text 是空,但 file_paths + prompt_extra 非空)

**验证:**
```bash
pytest tests/feishu_happy/test_service_post_file.py -v
```
期望: 3 个 case 全 PASS。

---

## Task 8 — `service.py`: quote / reply 中含 file 的处理

**目标:** 当前 `_fetch_parent_text(parent_id)` 只抽 text,扩展为 `_fetch_parent_files(parent_id) -> list[dict]`(返回父消息里包含的 file_meta 列表)。`_on_message_inner` 走完文本 / 图片合并后,再用 `parent_id` 拉一次父消息 file 列表,通过 `_ingest_metas` 落盘并 append 到 `file_paths`。

**步骤:**
1. 在 `service.py` 加 `_fetch_parent_files(parent_id) -> list[dict]`:
   - 复用 `GetMessageRequest` 拉父消息
   - `mtype == "file"`: 解析 `body.content` JSON → 单元素 list
   - `mtype == "post"`: 遍历 elements,挑出所有 `tag == "file"` → 多元素 list
   - 其它 mtype 返回 `[]`
   - 异常或 SDK 失败也返回 `[]`(不阻塞主流程)
2. 在 `_on_message_inner` 的 parent_id 处理段(就在 `_fetch_parent_text(parent_id)` 之后):
   ```python
   if parent_id and not text.startswith("/"):
       parent_metas = _fetch_parent_files(parent_id)
       if parent_metas:
           prompt_extra, parent_file_paths = _ingest_metas(
               _client, parent_id, chat_id, parent_metas,
           )
           if parent_file_paths:
               text = (text + "\n\n" + prompt_extra) if text else prompt_extra
               file_paths.extend(parent_file_paths)
   ```
   注意:`_ingest_metas` 用 `parent_id` 作 source(因为飞书要用父消息 mid 调 GetMessageResource),非当前消息 mid
3. 命令(`/` 开头)跳过这段,与 `_fetch_parent_text` 的判断保持一致
4. 写测试 `tests/feishu_happy/test_service_quote_file.py`:
   - `test_quote_file_message_ingested`:
     - 主消息 `msg_type=text` 内容 "@小李 看下这个",`parent_id="parent_xxx"`
     - monkeypatch `_fetch_parent_files` 返回 `[{"file_key":"k","file_name":"data.csv","file_size":1024}]`
     - monkeypatch `_ingest_metas` 返回 `("【附带文件】data.csv ...", [Path("/tmp/data.csv")])`
     - 断言 `handle_message` 收到的 `file_paths == [Path("/tmp/data.csv")]`
   - `test_quote_post_with_file`:
     - 父消息 mtype=post,content 内含 file 元素,`_fetch_parent_files` 解析后返回 1 项,后续行为同上
   - `test_quote_text_only_unchanged`:
     - 父消息 mtype=text 文本,`_fetch_parent_files` 返回 `[]`,`file_paths == []`
   - `test_command_skips_quote_file`:
     - 主消息 text="/threads",parent_id 有值,期望 `_fetch_parent_files` **不被调用**(`/` 开头跳过)

**验证:**
```bash
pytest tests/feishu_happy/test_service_quote_file.py -v
```
期望: 4 个 case 全 PASS。

---

## Task 9 — `message_handler.handle_message` 接 `file_paths`

**目标:** 给 `handle_message()` 加新 kwarg `file_paths: list[Path] | None = None`,在 prompt 进 Claude 之前,把"请用 Read 工具读这些文件"的提示拼到主 prompt 头部。Claude 拿到后会用 `Read` 工具按绝对路径读取。**不**修改 `claude_runner.run` 的签名(走 prompt 注入即可,跟现有 image_paths 同思路)。

**步骤:**
1. `handle_message(client, chat_id, text, image_bytes=None, sender_id="", message_id="", parent_id="", file_paths=None)`
2. 函数顶部:
   ```python
   file_paths = file_paths or []
   ```
3. 在调 `thread.get_runner().run(text, ...)` **之前** 把 `text` 改造:
   ```python
   if file_paths:
       paths_str = "\n".join(f"- {p}" for p in file_paths)
       text = (
           f"用户上传/引用了以下文件,请用 Read 工具读取这些绝对路径再回答:\n"
           f"{paths_str}\n\n"
           f"用户消息:\n{text}" if text else
           f"用户上传了以下文件,请用 Read 工具读取这些绝对路径并总结内容:\n{paths_str}"
       )
   ```
4. 命令分支(`/` 开头)不注入 file_paths(命令不该拿到文件)。这点已经被 `if text.startswith("/")` 提前 return 满足(命令分支早走 `_handle_command`)
5. `service.py` 最后的 `run_coroutine_threadsafe(handle_message(..., file_paths=file_paths))` 把 list 传进来(没值默认 `[]`)
6. 写测试 `tests/feishu_happy/test_handler_file_paths.py`:
   - 用 monkeypatch 替换 `thread.get_runner().run` 为 fake,捕获实际入参 `prompt`
   - 同时 monkeypatch `_reply_card` / `_create_card` / `_patch_card` 都返回 fake mid,避免真发卡
   - `test_file_paths_injected_in_prompt`:
     - 调 `handle_message(client, "C", "请总结", file_paths=[Path("/tmp/a.py"), Path("/tmp/b.csv")])`
     - 断言传给 runner.run 的 prompt 头部包含 "Read 工具" 和两条绝对路径
   - `test_no_file_paths_unchanged`:
     - file_paths=None,prompt == 原 text "请总结"(头部无 Read 提示)
   - `test_empty_text_only_files`:
     - text="",file_paths=[Path("/tmp/a.py")],prompt 仍包含路径,且不含 "用户消息:" 前缀

**验证:**
```bash
pytest tests/feishu_happy/test_handler_file_paths.py -v
```
期望: 3 个 case 全 PASS。

---

## Task 10 — `inbox_store.gc_loop()`: 7 天 + 1 GB LRU GC

**目标:** 实现 `async def gc_loop(interval_seconds: int = 86400)`,每次循环:① 删 `mtime` 早于 `now - GC_MAX_AGE_DAYS*86400` 的 `<chat>/<mid>` 子目录;② 累计目录总字节,若 > `GC_MAX_TOTAL_BYTES` 按 `mtime` 升序(最旧先删)删到达标。两条规则都作用于 mid 级目录(不删 chat 级父目录)。同时暴露同步版 `gc_once()` 给单元测试。

**步骤:**
1. 新增 `def _list_mid_dirs(root: Path) -> list[Path]`(扫两层 chat / mid)
2. `def _dir_size(p: Path) -> int`(rglob 累加)
3. `def gc_once(now: float | None = None) -> dict`:
   - `now = now or time.time()`
   - Phase 1 age 删除: `if now - dir.stat().st_mtime > GC_MAX_AGE_DAYS * 86400: shutil.rmtree(dir)`,记账 `aged_removed`
   - Phase 2 size 限额: 收集剩余 mid_dirs + size + mtime,sum 超 `GC_MAX_TOTAL_BYTES` → 按 mtime 升序 rmtree 直到累计 ≤ 上限,记账 `lru_removed`
   - 返回 `{"aged_removed": [...], "lru_removed": [...]}`
4. `async def gc_loop(interval_seconds: int = 86400)`:
   - 死循环 `try: gc_once(); except Exception: log.exception`,然后 `await asyncio.sleep(interval_seconds)`
5. 删除时容错:目录正在被读 / 不存在 → log.warning 不抛
6. 写测试 `tests/feishu_happy/test_inbox_store_gc.py`(用 `monkeypatch` 替换 `INBOX_ROOT = tmp_path`):
   - `test_gc_removes_aged_dir`:
     - 造 `tmp_path/c1/m_old/file.txt` 后 `os.utime(parent, (old_ts, old_ts))` 把 mtime 设为 8 天前
     - 造 `tmp_path/c1/m_new/file.txt`(mtime=now)
     - `gc_once(now=time.time())`,期望 `m_old` 被删,`m_new` 还在
   - `test_gc_lru_when_over_limit`:
     - monkeypatch `GC_MAX_TOTAL_BYTES = 100`(临时改小)
     - 造三个 mid 目录,各 80 bytes,mtime 依次 ts1<ts2<ts3,合计 240 > 100
     - `gc_once()` 期望先删 `m1`(80→160 还超),再删 `m2`(160-80=80 ≤ 100 停),m3 留
   - `test_gc_handles_missing_dir`:
     - 故意在 `gc_once` 中途 `shutil.rmtree` 提前删掉一个目录,函数 应不抛
   - `test_gc_loop_calls_gc_once_periodically`:
     - monkeypatch `gc_once` 计数,monkeypatch `asyncio.sleep` 第二次抛 `CancelledError` 退出循环
     - `await gc_loop(0.01)` 在 cancellation 前至少调过一次 `gc_once`

**验证:**
```bash
pytest tests/feishu_happy/test_inbox_store_gc.py -v
```
期望: 4 个 case 全 PASS;关键断言 `not (tmp_path/"c1"/"m_old").exists()`、被删 list 数量符合预期。

---

## Task 11 — `service.start()`: 启动 inbox GC asyncio task

**目标:** 在 `service.start()` 启动 WebSocket 长连接之前(`cli.start()` 之前),把 `inbox_store.configure(...)` 用 cfg.inbox 的值注入,然后通过 `_get_loop()` 拿到后台 loop 并 `asyncio.run_coroutine_threadsafe(inbox_store.gc_loop(), loop)`。GC task handle 存在 module-level 变量 `_gc_task`,关闭时 cancel(目前服务靠 SIGTERM 退出,不强求清理,但记录便于将来 stop)。

**步骤:**
1. `service.py` 顶部 `from feishu_happy import inbox_store`
2. `start(cfg)` 在 "构建飞书 client" 之后、"单实例锁"之前(顺序按现有 1-2-3-4 段插入步骤 2.5):
   ```python
   inbox_store.configure(
       root=Path(cfg.inbox.root).expanduser(),
       inline_text_limit_kb=cfg.inbox.inline_text_limit_kb,
       gc_max_age_days=cfg.inbox.gc_max_age_days,
       gc_max_total_gb=cfg.inbox.gc_max_total_gb,
   )
   loop = _get_loop()
   global _gc_task
   _gc_task = asyncio.run_coroutine_threadsafe(inbox_store.gc_loop(), loop)
   log.info("inbox GC task scheduled (root=%s)", inbox_store.INBOX_ROOT)
   ```
3. `_release_singleton()` 后(finally 块)加 `if _gc_task: _gc_task.cancel()`
4. 写测试 `tests/feishu_happy/test_service_start_gc.py`:
   - `test_start_schedules_gc_task`:
     - monkeypatch `lark.ws.Client.start` 立刻 raise `KeyboardInterrupt` 让 start() 退出 finally
     - monkeypatch `_get_loop` 返回 mock loop,记录 `run_coroutine_threadsafe` 调用
     - monkeypatch `inbox_store.configure` 计数
     - 调 `start(test_cfg)`,期望 `inbox_store.configure` 被调一次入参与 cfg 一致;`run_coroutine_threadsafe` 被调,第一个 arg 是 coroutine(`inbox_store.gc_loop()` 的返回)
   - `test_configure_root_expanduser`:
     - cfg.inbox.root="~/.feishu-happy/inbox-test",启动后 `inbox_store.INBOX_ROOT` 是绝对路径不含 `~`

**验证:**
```bash
pytest tests/feishu_happy/test_service_start_gc.py -v
```
期望: 2 个 case 全 PASS。

---

## Task 12 — 端到端冒烟:.py + .pdf 全链路

**目标:** 用最小化集成测试串起 service → inbox_store → message_handler:发送一个 `.py` 和一个 `.pdf` 的 file 消息(各一条),Claude runner 被 mock 仅捕获最终 prompt,断言 prompt 包含两个绝对路径以及 inline 的 .py 内容、.pdf 路径(.pdf 不 inline)。

**步骤:**
1. 新建 `tests/feishu_happy/test_e2e_file_smoke.py`,公共 fixture:
   - `monkeypatch INBOX_ROOT = tmp_path`
   - 给 `_client` 设 mock,`download_file_resource` monkeypatch 真实写文件
   - mock `claude_runner.ClaudeRunner.run` 返回 `("ok", [], "session-1")` 同时记录 prompt
2. `test_e2e_py_file_inlined`:
   - 构造 file 消息 `{"file_key":"k1","file_name":"hello.py","file_size":50}`,download_file_resource 写 `b"print('hi')\n"`
   - 走 `service.on_message`,等 loop run 完
   - 断言 `runner.run` 收到的 prompt 包含 `"绝对路径: " + str(tmp_path)` 子串、包含 `"print('hi')"`(inline 进去了)
3. `test_e2e_pdf_path_only`:
   - 构造 `.pdf` file 消息,download 写 4KB 二进制
   - prompt 包含 `.pdf` 绝对路径,但不含 `【文件内容】` 块(.pdf 不在 TEXT_EXTS)
4. `test_e2e_two_files_in_post`:
   - 构造 post 消息含 1 个 .py + 1 个 .csv 元素(混排 + 一句文字)
   - 断言 prompt 含两段 "【附带文件】",.py 的 inline 文本可见,.csv 的 inline 文本可见
5. `test_e2e_download_fail_no_dispatch`:
   - download_file_resource monkeypatch 全部返回 `False`
   - 期望 `runner.run` **未被调用**,且 `reply_rich_card` 被调一次(失败卡)

**验证:**
```bash
pytest tests/feishu_happy/test_e2e_file_smoke.py -v
```
期望: 4 个 case 全 PASS;prompt 字符串断言为关键产物。

---

## 收尾：跑完整套测试

```bash
pytest tests/feishu_happy/ -v
```
期望 task 1-12 共 32+ 个测试全 PASS,无 skip。

## 数据契约速查

`inbox_store.ingest_file()` 返回 prompt 片段 **格式**(message_handler 与 service 共享):
```
【附带文件】<file_name> (大小 <N> bytes)
绝对路径: <abs_path>
如需查看完整内容,请用 Read 工具读这个绝对路径。
[ 可选: \n\n【文件内容】\n```\n<txt 或截断>\n``` ]
```

`handle_message` 注入 Claude 的最终 prompt 头部:
```
用户上传/引用了以下文件,请用 Read 工具读取这些绝对路径再回答:
- <abs_path_1>
- <abs_path_2>

用户消息:
<原 text + 多个【附带文件】块>
```
