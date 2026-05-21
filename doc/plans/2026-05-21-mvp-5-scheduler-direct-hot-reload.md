# MVP-5: LocalScheduler direct 模式 + 热更新 + MCP 调度工具 实施 plan

> 配套设计:[doc/design/2026-05-21-feishu-io-and-scheduler-v1.md](../design/2026-05-21-feishu-io-and-scheduler-v1.md) §6.1 / §6.2 / §6.4 / §6.7 / §9 / §10 / §13

**Goal:** 把 MVP-4 已落地的 LocalScheduler 升级为完整版,加 (1) `direct` 多步执行 + 模板插值 (2) `tasks.json` mtime 热更新 (3) MCP 工具让 Claude 在对话里主动设/取消任务,实现"那帮你设个明天 9 点的提醒"自然语言闭环。

**Architecture:** `LocalScheduler` 在 MVP-4 的基础上新增三块——`_run_direct_actions` 串行调 tools 字典并按 `{{tool.result}}` 插值 ctx;后台 asyncio task 5s 轮询 tasks.json mtime 触发 `reload()` 走 added/removed/changed 三路差量;MCP server 注册 `schedule_task / delay_task / cancel_scheduled_task / list_scheduled_tasks`,实现写回 `task_tools.py` 后 in-process 调 scheduler.add/cancel + 落盘 tasks.json。所有改动单进程内闭环,不引入额外依赖。

**Tech Stack:** Python 3.11+、asyncio、croniter、mcp(stdio server,与 MVP-3 同套)、pytest + pytest-asyncio

---

## 自审决策(执行前明确,避免实现期反复)

1. **direct 与 agent 互斥**:同一 task `execution_mode` 二选一;`direct` 模式忽略 `prompt`,`agent` 模式忽略 `direct_actions`。schema 校验在加载阶段拦截"两个都填/两个都空",直接 `WARN + skip` 该 task。
2. **`_interpolate` 缺失 key 策略**:**fail-fast**——`{{a.result}}` 时 `ctx["a"]` 不存在则抛 `KeyError("interpolate: 'a' not in context")`,被 `_run_direct_actions` 捕获后短路并 `record_run("error", ...)`。注释里写明"为何不静默替换为空字符串:静默会让 feishu_send_text 把 'hi {{git.result}}' 真发出去,污染用户"。
3. **mtime 热更新边界**:轮询任务用 `await asyncio.sleep(poll)` + `os.stat(tasks_path).st_mtime`,变更时整体 reload 一次(不区分增/删/改源)。reload 内一次性 diff `added / removed / changed`,并发安全:reload 自身用 `asyncio.Lock` 串行化。文件被删 → `mtime=0`,触发 reload 看到空列表 → 全部 cancel。
4. **MCP `output_to` 默认值 fallback**:调用方未指定时,从环境变量 `FEISHU_HAPPY_CHAT_ID` 取当前会话 chat_id,组装 `chat:<chat_id>`。环境变量也没有则报错 `output_to required`(让 Claude 重新调一次明确指定)。
5. **cancel 不删行,只 disable**:`cancel_scheduled_task(tid)` → 改 `enabled=false` 后写回 tasks.json;reload 走 removed 分支 cancel asyncio task。这样误取消可手动改回 true 恢复,符合设计 §13 议题 6 的"配置态而非用户态"原则。
6. **direct tools 同步函数 vs 协程**:`load_direct_tools()` 返回 `dict[str, Callable]`,调用一律 `loop.run_in_executor(None, fn, **args)` 包同步函数;若 fn 本身是 coroutine function 用 `asyncio.iscoroutinefunction` 分支直接 `await fn(**args)`。这样上层(`feishu_send_text` 必须 async 调 SDK 协程)也能干净接入。

---

## 任务清单

### Task 1 — `direct_actions` schema 校验 + tasks.json 加载侧扩展

- 在 `feishu_happy/scheduler.py` 的 `_load_tasks()`(MVP-4 已有)里加 schema 校验:`execution_mode == "direct"` 时必须有非空 `direct_actions: list[dict]`,每项必须有 `tool: str`、`args: dict` 字段;`agent` 时必须有非空 `prompt: str`。
- 校验失败 → `log.warning` + 跳过该 task,不抛异常停服。
- **测试**(`tests/test_scheduler.py`):
  1. 写一份 tasks.json 含 1 条合法 direct + 1 条 agent + 1 条 direct 但 actions=[] → load 后 `list()` 只剩 2 条
  2. tool 字段缺失 → 该 task 被 skip,日志里能见 warning
  3. agent 模式 prompt 缺失 → 同样 skip
- 验收:`pytest tests/test_scheduler.py::test_schema_reject_invalid_direct -q` 绿

### Task 2 — direct tools registry + `load_direct_tools()`

- 新建 `feishu_happy/tools/task_tools.py`(本 MVP 主目录,既给 scheduler 用也给 MCP 用),先放空骨架 + `load_direct_tools() -> dict[str, Callable]` 工厂,默认注册稍后实现的 3 个内置 tool。
- `LocalScheduler.__init__` 已有 `tools: dict[str, Callable] | None = None` 形参(若 MVP-4 未实现先补),在 `service.start()` 处用 `tools=load_direct_tools()` 注入。
- **测试**:
  1. `load_direct_tools()` 返回 dict 含 `git_log_summary / feishu_send_text / read_file` 三个 key
  2. 自定义 dict `{"echo": lambda text: text}` 注入 `LocalScheduler(tools=...)`,通过 `_run_direct_actions` 调用拿到结果(此用例放 Task 4)
- 验收:`pytest tests/test_task_tools.py::test_load_direct_tools_has_builtins -q` 绿

### Task 3 — `_interpolate(args, context)` 模板插值

- 在 `scheduler.py` 实现 `_interpolate(args: dict, context: dict) -> dict`,移植 company `_interpolate` 但扩展支持:
  - `{{tool.result}}` → `context["tool"]["result"]`
  - `{{tool.result.field}}` → `context["tool"]["result"]["field"]`(result 是 dict 时)
  - `{{tool.result[0]}}` → `context["tool"]["result"][0]`(result 是 list 时)
- 缺失 key/index → `raise KeyError("interpolate: '<expr>' resolve failed")`(自审决策 2)。
- 非 str 类型 args(int/list/dict)原样透传不替换。
- **测试**:
  1. `{"text": "hi {{a.result}}"}` + `ctx={"a": {"result": "world"}}` → `{"text": "hi world"}`
  2. nested field:`ctx={"a": {"result": {"name": "李"}}}` + `"{{a.result.name}}"` → `"李"`
  3. list index:`ctx={"a": {"result": ["x","y"]}}` + `"{{a.result[0]}}"` → `"x"`
  4. 缺失 key → `pytest.raises(KeyError)`
- 验收:`pytest tests/test_scheduler.py -k interpolate -q` 全绿

### Task 4 — `_run_direct_actions(actions, cfg)` 串行执行

- 新增 method,签名 `async def _run_direct_actions(self, task_id, cfg) -> str`;参考 company 实现但适配:
  - `ctx = {}`;循环每个 action:`args = _interpolate(action["args"], ctx)`;`tool_fn = self._tools[action["tool"]]`
  - 同步函数走 `loop.run_in_executor(None, lambda: tool_fn(**args))`,coroutine function 直接 `await tool_fn(**args)`(`asyncio.iscoroutinefunction` 分支)
  - 结果存 `ctx[tool_name] = {"result": raw}`
  - 任一步抛异常 → 短路 return,在外层 `_fire` 捕获后 `record_run("error", str(e))`
- 最后一步的 result 作为整体返回值;若 cfg `output_to` 非空,由 `_fire` 调 `output_fn`(已有逻辑);direct actions 内某步已经发消息时,可在 cfg 里设 `output_to=null` 跳过外层输出。
- **测试**:
  1. 链式 2 步:`fetch` 返回 `"hello"` → `echo` 接 `"{{fetch.result}}"` → 返回 `"hello"`
  2. 中间步报错:第 1 步 ok,第 2 步抛 → `_run_direct_actions` 抛异常被 `_fire` 捕获,`task_runs.jsonl` 末行 status=error
  3. 未知 tool:`{"tool": "nonexistent"}` → KeyError 短路
- 验收:`pytest tests/test_scheduler.py::test_run_direct_actions_chain -q` 绿

### Task 5 — `_fire` 区分 agent / direct 分支

- 改造 MVP-4 `_fire(task_id, cfg)`(它当前应该只走 agent_fn):依据 `cfg.get("execution_mode", "agent")` 路由到 `agent_fn(prompt, ctx)` 或 `_run_direct_actions(task_id, cfg)`。
- direct 分支拿到 result 后同样调 `output_fn(cfg["output_to"], cfg["name"], result)`(若 output_to 非空)。
- 两个分支共用 `_record_run` 落 jsonl 历史(Task 1 / MVP-4 已有)。
- **测试**:
  1. cfg 含 `execution_mode=direct + direct_actions=[...]` 触发 → `_run_direct_actions` 被调,`agent_fn` 不被调(用 mock 验证)
  2. cfg 含 `execution_mode=agent` → 反向
  3. `execution_mode` 缺失 → 默认 agent
- 验收:`pytest tests/test_scheduler.py::test_fire_routes_by_mode -q` 绿

### Task 6 — 内置 tool `git_log_summary(since, cwd?) -> str`

- 在 `feishu_happy/tools/task_tools.py` 实现:`since` 支持 `"monday"/"yesterday"/"7d"/ISO 日期`,翻译成 `git log --since=<...>` 参数(简单映射:monday→`monday`,7d→`7.days.ago`,其他原样透传给 git)。
- `cwd` 默认 `Path.cwd()`;subprocess 跑 `git log --pretty=format:'%h %s (%an)' --since=<since>`,捕获 stdout 返回字符串(超 4 KB 截断)。
- 失败(非 git repo / git 不存在)→ 返回 `"[git_log_summary] 错误: <reason>"` 不抛(direct chain 第二步还可能用),由 `_run_direct_actions` 决定是否短路。
- **测试**(`tests/test_task_tools.py`):
  1. tmp_path 里 `git init && git commit -m a && git commit -m b`,调 `git_log_summary(since="1.year.ago", cwd=tmp)` → 含 "a" 和 "b"
  2. 非 git 目录调 → 返回字符串以 `[git_log_summary] 错误` 开头
- 验收:`pytest tests/test_task_tools.py -k git_log -q` 绿

### Task 7 — 内置 tool `feishu_send_text(chat_id, text) -> str`

- 实现 `feishu_send_text`,声明为 `async def`(因 SDK 调用是 IO 协程)。
- 内部 `from feishu_happy.feishu_sdk import send_text` (或 MVP-3 已有 send_card 包装),传入 `chat_id, text` 调用。
- 返回 `"ok"` 或 `f"err: {exc}"` 字符串(给 chain 后续步骤可见)。
- client 实例从 module-level singleton 取(`feishu_sdk.get_client()`),与 MVP-3 MCP feishu_io_tools.py 同模式。
- **测试**:
  1. monkeypatch `feishu_sdk.send_text` 为 mock,调 `await feishu_send_text("oc_x", "hi")` → mock 被调用 1 次,参数对得上
  2. mock 抛异常 → 返回 `"err: ..."`
- 验收:`pytest tests/test_task_tools.py -k feishu_send_text -q` 绿

### Task 8 — 内置 tool `read_file(path, max_bytes=8192) -> str`

- 实现 `read_file(path: str, max_bytes: int = 8192)`:
  - 路径展开 `~`;`Path(path).resolve()`
  - 大小超 `max_bytes` → 截断后追加 `"\n…(truncated)"`
  - 二进制(尝试 `bytes.decode("utf-8")` 失败)→ 返回 `"[read_file] 错误: 二进制文件,拒绝读取"`
  - 文件不存在 → 返回 `"[read_file] 错误: 文件不存在"`
- 不抛异常(同 git_log_summary 风格)。
- **测试**:
  1. 写一个 100 字节文本文件,`read_file(p, max_bytes=50)` → 返回长度 ≤ 50 + truncated 后缀
  2. 写一个 PNG header(`b"\x89PNG..."`),调 → 含"二进制"字样
  3. 不存在路径 → 含"文件不存在"
- 验收:`pytest tests/test_task_tools.py -k read_file -q` 绿

### Task 9 — mtime 热更新框架:`_watch_tasks_file()` asyncio loop

- 在 `LocalScheduler` 加 method `async def _watch_tasks_file(self)`:无限 loop,每 `self._mtime_poll_seconds`(从 cfg 读,默认 5)`stat(self._tasks_path).st_mtime`,与上次值比较;变化 → `await self.reload()`。
- 文件不存在 → 视作 `mtime=0`,触发一次空 reload;首次启动也跑一次 reload(对齐内存与磁盘)。
- 在 `start()` 末尾 `self._watch_task = asyncio.create_task(self._watch_tasks_file())`;`stop()` 里 cancel。
- **测试**:
  1. 用 tmp_path 写 1 条 task,`mtime_poll_seconds=0.05` 启动 scheduler;sleep 0.1;改文件加 1 条;sleep 0.2;`scheduler.list()` 应有 2 条
  2. 文件被删除 → list 为空
- 验收:`pytest tests/test_scheduler.py::test_watch_tasks_file_picks_up_changes -q` 绿

### Task 10 — `reload()` diff 算法:added / removed / changed

- 实现 `async def reload(self)`(若 MVP-4 仅占位则补全):
  - 用 `asyncio.Lock` 防止并发;读 tasks.json → schema 校验后 `new_map = {id: cfg for ... if enabled}`
  - `old_map = {t["id"]: t for t in self._config}`
  - **removed** = `old.keys() - new.keys()`:`self._loops[tid].cancel()`、`del self._loops[tid]`、`self._status.pop(tid)`
  - **changed** = 同 id 但 cfg 关键字段(trigger / execution_mode / prompt / direct_actions / output_to / timeout_seconds / enabled)diff:cancel + 重启 loop(走 `skip_catchup=True` 避免改 cron 立刻补跑,与 company 一致)
  - **added** = `new.keys() - old.keys()`:启动新 loop
  - 末尾 `self._config = list(new_map.values())`
- **测试**(三组,各自独立):
  1. added:start 时 1 条 → 写文件加 1 条 → list 2 条,id 集合包含新 id
  2. removed:start 时 2 条 → 改文件 enabled=false → list 1 条
  3. changed:同 id 改 cron `"0 9 * * *"` → `"0 10 * * *"` → 旧 asyncio task 被 cancel,新 task 在 `self._loops[tid]`(可用 `id(task)` 验证不是同一个对象)
- 验收:`pytest tests/test_scheduler.py -k reload_diff -q` 绿

### Task 11 — reload 失败保留旧 + WARN

- `reload()` 整体 try/except:JSON 解析失败 / schema 全错 / IO 报错 → `log.warning("reload failed, keeping old config: %s", exc)`,**不更新** `self._config / self._loops`,直接 return;watch_tasks_file 持续轮询,下次 mtime 变化继续尝试。
- **测试**:
  1. start 时合法 1 条;写一份非法 JSON(`"{not json"`)→ sleep 0.2 → list 仍是原来 1 条,日志含 "reload failed"
  2. 写回合法 2 条 → list 变 2 条(自愈)
- 验收:`pytest tests/test_scheduler.py::test_reload_keeps_old_on_error -q` 绿

### Task 12 — mcp_server.py 注册调度工具

- 在 `feishu_happy/mcp_server.py`(MVP-3 框架)新增工具注册块,从 `feishu_happy.tools.task_tools` 导入 4 个 handler:`schedule_task / delay_task / cancel_scheduled_task / list_scheduled_tasks`。
- handler 通过模块级 `_scheduler: LocalScheduler | None` 拿 scheduler 实例(`service.start()` 启动 MCP 子进程时通过共享内存/单例注入,与 MVP-3 feishu_io_tools 同套机制——若 MVP-3 用 `set_global_client(...)` 模式,这里同步加 `set_global_scheduler(scheduler)`)。
- 工具 schema 用 mcp Python SDK 的 `@server.list_tools` + `@server.call_tool` 注册,JSONSchema 入参定义清晰。
- **测试**:`pytest tests/test_mcp_server.py::test_scheduler_tools_listed -q`,`list_tools` 返回的工具名集合包含这 4 个。
- 验收:绿

### Task 13 — MCP `schedule_task(cron, prompt, output_to?, name?)`

- 在 `task_tools.py` 实现 handler:
  - 校验 `cron` 字符串 `croniter.is_valid(cron)`,失败抛 `ValueError`
  - 生成 `task_id = "t-" + uuid4().hex[:8]`
  - 组装 cfg:`{id, name: name or prompt[:20], enabled: true, trigger: {type:"cron", cron}, execution_mode: "agent", prompt, output_to: output_to or _resolve_default_output()}`
  - `await _scheduler.add(cfg)`(MVP-4 已有 `add()`,内部 append 到 _config + 写回 tasks.json + 启动 loop;若没写回功能,本任务补上"写回 tasks.json"逻辑)
  - 返回 `{"task_id": tid}`
- `_resolve_default_output()`:读 `os.environ["FEISHU_HAPPY_CHAT_ID"]` → `f"chat:{...}"`;缺失抛 `ValueError("output_to required")`(自审决策 4)。
- **测试**:
  1. mock scheduler,调 `schedule_task(cron="0 9 * * *", prompt="x", output_to="chat:oc_a")` → scheduler.add 被调,arg 是合法 cfg
  2. 非法 cron `"abc"` → ValueError
  3. 不传 output_to + 设 `FEISHU_HAPPY_CHAT_ID=oc_b` env → cfg 里 output_to == "chat:oc_b"
- 验收:`pytest tests/test_task_tools.py -k schedule_task -q` 绿

### Task 14 — MCP `delay_task(delay_seconds | fire_at, prompt, output_to?, name?)`

- 入参 `delay_seconds: int | None` 与 `fire_at: str | None`(ISO 8601)二选一;两个都给/都不给 → ValueError。
- `fire_at` 解析:`datetime.fromisoformat(fire_at).timestamp()`;`delay_seconds` → `time.time() + delay_seconds` 同样落在 `trigger.fire_at`。
- 组装 cfg:`{id, name, enabled: true, trigger: {type: "delay", delay_seconds, fire_at}, execution_mode: "agent", prompt, output_to, one_shot: true}`,`await _scheduler.add(cfg)`。
- **测试**:
  1. `delay_task(delay_seconds=60, prompt="r", output_to="chat:oc_a")` → cfg.trigger.delay_seconds==60、fire_at≈now+60
  2. `delay_task(fire_at="2026-05-22T09:00:00", ...)` → fire_at 解析正确
  3. 两个都传 → ValueError
- 验收:`pytest tests/test_task_tools.py -k delay_task -q` 绿

### Task 15 — MCP `cancel_scheduled_task / list_scheduled_tasks`

- `cancel_scheduled_task(task_id)`:走 `_scheduler.cancel(task_id)`(自审决策 5——MVP-4 的 cancel 应只 disable + 写回 tasks.json,这里若行为是真删则改为 `enabled=false`)。返回 `{"ok": true}`,任务不存在 → `{"ok": false, "reason": "not found"}`。
- `list_scheduled_tasks()`:`_scheduler.list()` 返回 list[dict],每条含 `id / name / trigger / execution_mode / enabled / next_run / last_run`。
- **测试**:
  1. add 一条 → cancel → list 里 enabled=false,且对应 asyncio loop 已 cancel
  2. cancel 不存在 id → ok=false
  3. list 返回结构包含必备字段
- 验收:`pytest tests/test_task_tools.py -k 'cancel_scheduled or list_scheduled' -q` 绿

### Task 16 — 端到端集成验证

- 启动 `feishu-happy run`,在飞书会话里发"帮我设个 1 分钟后的提醒,提醒我 review PR 123" → 验证:
  1. Claude 子进程通过 MCP 调 `delay_task(delay_seconds=60, prompt="提醒我 review PR 123", output_to="chat:<current>")`,收到 `task_id`
  2. `~/.feishu-happy/tasks.json` 新增 1 条 delay 任务
  3. 60s 后飞书收到 `⏰ <task_name>` 卡片(走 agent_fn → claude 执行 → output_fn 路径)
- 同时手动改 tasks.json 加一条 cron `0 * * * *` 验热更新 → 5s 内 `scheduler.list()` 看到新条目(查 `~/.feishu-happy/task_runs.jsonl` 或加日志确认 reload 触发)
- direct 模式冒烟:写一条 weekly cron + `direct_actions=[git_log_summary, feishu_send_text]`,改 cron 为最近 1 分钟,等触发,验飞书收到 git log 摘要
- 验收:三个场景都过,记录到 `doc/notes/2026-05-21-mvp-5-smoke.md`(可选,失败再补)

---

## 测试约束

- pytest-asyncio,时间用 `monkeypatch` patch `time.time` 或用 `asyncio.sleep(0.05)` 驱动
- mtime 监控测试:`tmp_path` + 真实 stat,但 `mtime_poll_seconds=0.05`
- direct tools 测试 in-process call(不必经 MCP)
- MCP tool 测试用 in-process LocalScheduler 实例 + `set_global_scheduler(scheduler)` 注入,不必起子进程
- reload diff 测试:用 `LocalScheduler.list()` 验 enabled 集合,用 `id(task)` 或 `task.cancelled()` 验 changed 路径
- 所有测试加 cleanup:`scheduler.stop()` 在 fixture teardown 里调,避免 asyncio task 泄漏

---

## 不在范围

- event / webhook 触发器(schema 留位,不实现)
- MCP `feishu_recent_image`(设计 §4.2.5 已标 MVP 不做)
- 把 webhook 执行模式接 direct chain(同上)
- tasks.json 的 schema migration / 版本号

完成后,LocalScheduler 即对齐 company AgentScheduler 的核心能力(去掉 PG / NOTIFY / API server 三块),后续可平滑接入 event 触发或迁移到外部存储,无需重构核心循环。
