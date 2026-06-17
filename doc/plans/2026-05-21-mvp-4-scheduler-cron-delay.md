# MVP-4: LocalScheduler cron+delay+agent 模式 实施 plan

> 配套设计:[doc/design/2026-05-21-feishu-io-and-scheduler-v1.md](../design/2026-05-21-feishu-io-and-scheduler-v1.md) §3、§6.1、§6.2、§6.3、§6.4、§6.5、§6.6、§6.8、§7、§8、§9、§10、§13

**Goal:** 给 feishu-happy 加上本地定时任务能力,支持 cron 与 delay 触发,执行 Claude agent + 卡片回发到 chat / user。

**Architecture:** 单进程内嵌 `LocalScheduler`,无 PG / 无 HTTP server——配置存 `~/.feishu-happy/tasks.json`(原子写),历史以 JSONL 追加 `~/.feishu-happy/task_runs.jsonl`,每个 enabled task 一个 `asyncio.Task`(cron 用 croniter 算下次触发,delay 用 fire_at 绝对时间),通过 `agent_fn`(Claude `run_oneshot`)+ `output_fn`(飞书 `send_card`)注入解耦,thread 用 `__sched/<task_id>` 隔离不抢用户 thread。

**Tech Stack:** Python 3.11+、asyncio、croniter、pytest、pytest-asyncio

---

## Task 1: 加 croniter 依赖 + [scheduler] config 节

**Files:**
- `pyproject.toml`
- `feishu_happy/config.py`
- `tests/test_config_scheduler.py` (新)

**Steps:**

1. `pyproject.toml` 的 `dependencies` 数组追加 `"croniter>=2.0"`,`[project.optional-dependencies].dev` 追加 `"pytest-asyncio>=0.23"`。
2. `config.py` 加 `SchedulerConfig` 数据类:

   ```python
   @dataclass
   class SchedulerConfig:
       enabled: bool = True
       tasks_path: str = ""      # 留空 → load() 时填 ~/.feishu-happy/tasks.json
       runs_path: str = ""       # 留空 → load() 时填 ~/.feishu-happy/task_runs.jsonl
       default_timeout_seconds: int = 300
   ```

   并把 `SchedulerConfig` 加进 `Config`:`scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)`。
3. `config.load()` 增加解析:

   ```python
   sched_raw = raw.get("scheduler") or {}
   home = Path.home() / ".feishu-happy"
   scheduler = SchedulerConfig(
       enabled=bool(sched_raw.get("enabled", True)),
       tasks_path=sched_raw.get("tasks_path") or str(home / "tasks.json"),
       runs_path=sched_raw.get("runs_path") or str(home / "task_runs.jsonl"),
       default_timeout_seconds=int(sched_raw.get("default_timeout_seconds", 300)),
   )
   ```

   并在 `return Config(...)` 里把 `scheduler=scheduler` 传进去。
4. `config.save()` 在 `[access]` 后追加 `[scheduler]` 段:

   ```python
   lines.append("[scheduler]")
   lines.append(f"enabled = {'true' if cfg.scheduler.enabled else 'false'}")
   lines.append(f"tasks_path = {_esc(cfg.scheduler.tasks_path)}")
   lines.append(f"runs_path = {_esc(cfg.scheduler.runs_path)}")
   lines.append(f"default_timeout_seconds = {cfg.scheduler.default_timeout_seconds}")
   lines.append("")
   ```
5. `tests/test_config_scheduler.py`:

   ```python
   # tests/test_config_scheduler.py
   # Tests for [scheduler] config section / [scheduler] 配置段测试
   from pathlib import Path
   from feishu_happy.config import load, save, Config, FeishuConfig, SchedulerConfig

   def test_scheduler_default_load_from_minimal_toml(tmp_path):
       """Minimal toml without [scheduler] should fall back to defaults / 缺 [scheduler] 段时回退默认值。"""
       p = tmp_path / "config.toml"
       p.write_text('[feishu]\napp_id="x"\napp_secret="y"\n')
       cfg = load(p)
       assert cfg.scheduler.enabled is True
       assert cfg.scheduler.tasks_path.endswith("tasks.json")
       assert cfg.scheduler.default_timeout_seconds == 300

   def test_scheduler_roundtrip(tmp_path):
       """save → load returns same scheduler block / save 后 load 还原配置。"""
       p = tmp_path / "config.toml"
       cfg = Config(
           feishu=FeishuConfig(app_id="x", app_secret="y"),
           scheduler=SchedulerConfig(enabled=False, tasks_path="/tmp/t.json",
                                     runs_path="/tmp/r.jsonl",
                                     default_timeout_seconds=60),
       )
       save(cfg, p)
       cfg2 = load(p)
       assert cfg2.scheduler.enabled is False
       assert cfg2.scheduler.tasks_path == "/tmp/t.json"
       assert cfg2.scheduler.default_timeout_seconds == 60
   ```
6. 跑 `pytest tests/test_config_scheduler.py -q`。

---

## Task 2: tasks.json schema + 原子读写

**Files:**
- `feishu_happy/scheduler.py` (新,只先写存储相关)
- `tests/test_scheduler_store.py` (新)

**Steps:**

1. 新建 `feishu_happy/scheduler.py`,先放 schema 注释 + 存储工具:

   ```python
   """
   LocalScheduler — feishu-happy 单进程定时任务。
   LocalScheduler — Single-process scheduler for feishu-happy.

   Schema (~/.feishu-happy/tasks.json):
       [
         {
           "id": "t-001",
           "name": "...",
           "enabled": true,
           "trigger": {"type": "cron", "cron": "0 9 * * *"}
                      | {"type": "delay", "delay_seconds": 300, "fire_at": 1747805400.0},
           "execution_mode": "agent",          # 本 MVP 仅支持 agent
           "prompt": "...",
           "output_to": "chat:oc_xxx" | "user:ou_xxx",
           "timeout_seconds": 300,
           "one_shot": true,                    # delay 任务默认 true,触发后 enabled=false
           "last_run_at": 1747800000.0,         # POSIX ts;catch-up 比较基准
           "last_run_status": "success" | "error" | "timeout",
           "created_at": 1747800000.0
         }
       ]
   """
   from __future__ import annotations
   import asyncio
   import json
   import logging
   import os
   import time
   import uuid
   from pathlib import Path
   from typing import Any, Awaitable, Callable

   log = logging.getLogger("feishu_happy.scheduler")


   def _load_tasks(path: Path) -> list[dict]:
       """Load tasks.json. Corrupt file → empty list + warning. / 损坏文件返回空列表并告警。"""
       if not path.exists():
           return []
       try:
           data = json.loads(path.read_text(encoding="utf-8"))
           if not isinstance(data, list):
               log.warning("tasks.json root is not a list, treat as empty: %s", path)
               return []
           return data
       except Exception as exc:
           log.warning("tasks.json corrupted (%s); keeping empty in-memory state.", exc)
           return []


   def _save_tasks_atomic(path: Path, tasks: list[dict]) -> None:
       """Atomic write: tmp + rename. / 原子写:先写 .tmp 再 rename。"""
       path.parent.mkdir(parents=True, exist_ok=True)
       tmp = path.with_suffix(path.suffix + ".tmp")
       tmp.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
       tmp.replace(path)
   ```
2. `tests/test_scheduler_store.py`:

   ```python
   # tests/test_scheduler_store.py
   # Persistence tests / 持久化层测试
   from pathlib import Path
   from feishu_happy.scheduler import _load_tasks, _save_tasks_atomic

   def test_save_then_load_roundtrip(tmp_path):
       """Write → read should return identical list / 写后读应一致。"""
       p = tmp_path / "tasks.json"
       data = [{"id": "t-1", "name": "demo", "enabled": True}]
       _save_tasks_atomic(p, data)
       assert _load_tasks(p) == data

   def test_load_missing_file_returns_empty(tmp_path):
       """Missing file → []  / 文件不存在返回空列表。"""
       assert _load_tasks(tmp_path / "nope.json") == []

   def test_load_corrupt_file_returns_empty(tmp_path, caplog):
       """Corrupt JSON → [] + warning, no crash / 损坏文件不停服。"""
       p = tmp_path / "tasks.json"
       p.write_text("{ not json", encoding="utf-8")
       assert _load_tasks(p) == []
       assert any("corrupt" in r.message.lower() for r in caplog.records)

   def test_atomic_write_no_partial(tmp_path):
       """tmp file should be cleaned by rename (no .tmp left) / rename 后 .tmp 应消失。"""
       p = tmp_path / "tasks.json"
       _save_tasks_atomic(p, [{"id": "x"}])
       assert not (tmp_path / "tasks.json.tmp").exists()
   ```
3. 跑 `pytest tests/test_scheduler_store.py -q`。

---

## Task 3: JSONL 历史 _record_run

**Files:**
- `feishu_happy/scheduler.py`
- `tests/test_scheduler_history.py` (新)

**Steps:**

1. 在 `scheduler.py` 加:

   ```python
   def _record_run(runs_path: Path, task_id: str, task_name: str,
                   triggered_at: float, finished_at: float,
                   status: str, output: str) -> None:
       """Append one JSONL line. / 追加一行 JSONL 历史。"""
       runs_path.parent.mkdir(parents=True, exist_ok=True)
       line = json.dumps({
           "task_id": task_id,
           "task_name": task_name,
           "triggered_at": triggered_at,
           "finished_at": finished_at,
           "duration_ms": int((finished_at - triggered_at) * 1000),
           "status": status,
           "output_brief": (output or "")[:500],
       }, ensure_ascii=False)
       with runs_path.open("a", encoding="utf-8") as f:
           f.write(line + "\n")
   ```
2. 测试:

   ```python
   # tests/test_scheduler_history.py
   # JSONL run history append / JSONL 历史追加测试
   import json
   from feishu_happy.scheduler import _record_run

   def test_append_one_line(tmp_path):
       """One call → one parseable JSON line. / 一次调用追加一行可解析 JSON。"""
       p = tmp_path / "runs.jsonl"
       _record_run(p, "t-1", "demo", 1000.0, 1001.5, "success", "hello world")
       lines = p.read_text(encoding="utf-8").splitlines()
       assert len(lines) == 1
       row = json.loads(lines[0])
       assert row["task_id"] == "t-1"
       assert row["status"] == "success"
       assert row["duration_ms"] == 1500
       assert row["output_brief"] == "hello world"

   def test_truncate_long_output(tmp_path):
       """output_brief should be capped at 500 chars / output_brief 截断至 500 字符。"""
       p = tmp_path / "runs.jsonl"
       _record_run(p, "t-1", "demo", 0.0, 0.0, "success", "x" * 1000)
       row = json.loads(p.read_text(encoding="utf-8").splitlines()[0])
       assert len(row["output_brief"]) == 500

   def test_multiple_appends(tmp_path):
       """Three calls → three lines / 三次调用追加三行。"""
       p = tmp_path / "runs.jsonl"
       for i in range(3):
           _record_run(p, f"t-{i}", "demo", 0.0, 0.0, "success", "")
       assert len(p.read_text(encoding="utf-8").splitlines()) == 3
   ```
3. 跑 `pytest tests/test_scheduler_history.py -q`。

---

## Task 4: LocalScheduler 数据态 CRUD(add / list / cancel / run_once)

**Files:**
- `feishu_happy/scheduler.py`
- `tests/test_scheduler_crud.py` (新)

**Steps:**

1. 写 `LocalScheduler` 类骨架(只数据态,不启 loop):

   ```python
   class LocalScheduler:
       """In-process scheduler. / 进程内调度器。"""

       def __init__(
           self,
           tasks_path: Path,
           runs_path: Path,
           agent_fn: Callable[[str, dict], Awaitable[str]],
           output_fn: Callable[[str, str, str], Awaitable[None]],
           default_timeout: int = 300,
       ):
           self.tasks_path = Path(tasks_path)
           self.runs_path = Path(runs_path)
           self.agent_fn = agent_fn
           self.output_fn = output_fn
           self.default_timeout = default_timeout
           self._tasks: list[dict] = _load_tasks(self.tasks_path)
           self._loops: dict[str, asyncio.Task] = {}      # task_id → asyncio.Task
           self._mutex = asyncio.Lock()
           self._running = False

       # ── data-only CRUD ─────────────────────────────────────────────
       def list(self) -> list[dict]:
           """Return a snapshot copy. / 返回任务列表快照。"""
           return [dict(t) for t in self._tasks]

       def _find(self, task_id: str) -> dict | None:
           return next((t for t in self._tasks if t.get("id") == task_id), None)

       async def add(self, cfg: dict) -> str:
           """Append a task; assign id if missing; persist; spawn loop if running. / 添加任务并启动 loop。"""
           async with self._mutex:
               cfg.setdefault("id", "t-" + uuid.uuid4().hex[:8])
               cfg.setdefault("enabled", True)
               cfg.setdefault("execution_mode", "agent")
               cfg.setdefault("created_at", time.time())
               self._tasks.append(cfg)
               _save_tasks_atomic(self.tasks_path, self._tasks)
           if self._running and cfg["enabled"]:
               self._spawn_loop(cfg)
           return cfg["id"]

       async def update(self, task_id: str, patch: dict) -> bool:
           """Update fields and restart its loop. / 更新字段并重启 loop。"""
           async with self._mutex:
               t = self._find(task_id)
               if not t:
                   return False
               t.update(patch)
               _save_tasks_atomic(self.tasks_path, self._tasks)
           # 重启 loop
           self._cancel_loop(task_id)
           if self._running and t.get("enabled"):
               self._spawn_loop(t)
           return True

       async def cancel(self, task_id: str) -> bool:
           """Disable (do not delete) + cancel loop. / 关闭(不删除行)并取消 loop。"""
           async with self._mutex:
               t = self._find(task_id)
               if not t:
                   return False
               t["enabled"] = False
               _save_tasks_atomic(self.tasks_path, self._tasks)
           self._cancel_loop(task_id)
           return True

       async def run_once(self, task_id: str) -> str | None:
           """Fire immediately, bypass schedule. / 立刻触发一次,绕过定时。"""
           t = self._find(task_id)
           if not t:
               return None
           return await self._fire(task_id, t)

       # 占位:Task 5/6 才实现
       def _spawn_loop(self, cfg: dict) -> None: ...
       def _cancel_loop(self, task_id: str) -> None:
           tk = self._loops.pop(task_id, None)
           if tk and not tk.done():
               tk.cancel()
       async def _fire(self, task_id: str, cfg: dict) -> str: ...
   ```
2. 测试 `tests/test_scheduler_crud.py`:

   ```python
   # tests/test_scheduler_crud.py
   # CRUD-only tests (no asyncio loops yet) / 纯数据态 CRUD 测试
   import asyncio, pytest
   from pathlib import Path
   from feishu_happy.scheduler import LocalScheduler

   async def _agent_fn(prompt, ctx):
       return f"ran:{prompt[:20]}"
   async def _output_fn(target, name, result):
       pass

   def _make(tmp_path):
       return LocalScheduler(
           tasks_path=tmp_path/"tasks.json",
           runs_path=tmp_path/"runs.jsonl",
           agent_fn=_agent_fn, output_fn=_output_fn,
       )

   @pytest.mark.asyncio
   async def test_add_then_list(tmp_path):
       """add → list returns the task / add 后 list 包含。"""
       s = _make(tmp_path)
       tid = await s.add({"name":"demo","trigger":{"type":"cron","cron":"0 9 * * *"},"prompt":"x","output_to":"chat:oc_a"})
       assert tid.startswith("t-")
       items = s.list()
       assert len(items) == 1 and items[0]["id"] == tid

   @pytest.mark.asyncio
   async def test_persisted_to_disk(tmp_path):
       """tasks.json should reflect added task / tasks.json 应同步落盘。"""
       s = _make(tmp_path)
       await s.add({"name":"a","trigger":{"type":"cron","cron":"* * * * *"},"prompt":"p","output_to":"chat:c"})
       assert (tmp_path/"tasks.json").exists()
       s2 = _make(tmp_path)
       assert len(s2.list()) == 1

   @pytest.mark.asyncio
   async def test_cancel_disables(tmp_path):
       """cancel sets enabled=false but keeps row / cancel 后 enabled=false 但保留。"""
       s = _make(tmp_path)
       tid = await s.add({"name":"a","trigger":{"type":"cron","cron":"* * * * *"},"prompt":"p","output_to":"chat:c"})
       await s.cancel(tid)
       items = s.list()
       assert items[0]["enabled"] is False

   @pytest.mark.asyncio
   async def test_run_once_calls_fire(tmp_path, monkeypatch):
       """run_once should reach _fire / run_once 应触发 _fire。"""
       s = _make(tmp_path)
       called = {}
       async def _fake_fire(tid, cfg):
           called["x"] = tid
           return "ok"
       monkeypatch.setattr(s, "_fire", _fake_fire)
       tid = await s.add({"name":"a","trigger":{"type":"cron","cron":"* * * * *"},"prompt":"p","output_to":"chat:c"})
       await s.run_once(tid)
       assert called["x"] == tid
   ```
3. 跑 `pytest tests/test_scheduler_crud.py -q`。

---

## Task 5: delay task `_delay_loop` + start/stop

**Files:**
- `feishu_happy/scheduler.py`
- `tests/test_scheduler_delay.py` (新)

**Steps:**

1. 在 `LocalScheduler` 加 `start / stop / _spawn_loop / _delay_loop` + `_fire` 雏形:

   ```python
   async def start(self) -> None:
       """Spawn loops for all enabled tasks. / 启动所有 enabled 任务的 loop。"""
       async with self._mutex:
           self._running = True
           for cfg in self._tasks:
               if cfg.get("enabled"):
                   self._spawn_loop(cfg)
       log.info("scheduler started: %d active loops", len(self._loops))

   async def stop(self) -> None:
       """Cancel all loops. / 取消所有 loop。"""
       self._running = False
       for tk in list(self._loops.values()):
           tk.cancel()
       # 给 cancel 一拍
       await asyncio.sleep(0)
       self._loops.clear()

   def _spawn_loop(self, cfg: dict) -> None:
       """Pick cron or delay loop based on trigger.type. / 按 trigger.type 选 loop。"""
       tid = cfg["id"]
       self._cancel_loop(tid)
       ttype = (cfg.get("trigger") or {}).get("type", "cron")
       if ttype == "delay":
           self._loops[tid] = asyncio.create_task(self._delay_loop(tid, cfg))
       else:
           self._loops[tid] = asyncio.create_task(self._cron_loop(tid, cfg))

   async def _delay_loop(self, task_id: str, cfg: dict) -> None:
       """Delay trigger: sleep until fire_at, fire once, optionally one_shot disable. / 延时触发 loop。"""
       try:
           trigger = cfg.get("trigger") or {}
           # fire_at 优先(支持重启续期);否则 now + delay_seconds
           fire_at = trigger.get("fire_at")
           if not fire_at:
               fire_at = time.time() + int(trigger.get("delay_seconds") or 0)
               trigger["fire_at"] = fire_at
               _save_tasks_atomic(self.tasks_path, self._tasks)
           remaining = fire_at - time.time()
           if remaining > 0:
               await asyncio.sleep(remaining)
           # 触发(超时由 _fire 内部 wait_for 控制)
           await self._fire_with_timeout(task_id, cfg)
           # one_shot 默认 true
           if cfg.get("one_shot", True):
               cfg["enabled"] = False
               async with self._mutex:
                   _save_tasks_atomic(self.tasks_path, self._tasks)
       except asyncio.CancelledError:
           raise

   async def _cron_loop(self, task_id: str, cfg: dict) -> None: ...   # Task 6 实现

   async def _fire_with_timeout(self, task_id: str, cfg: dict) -> None:
       """Wrap _fire in wait_for. / 包装超时控制。"""
       to = int(cfg.get("timeout_seconds", self.default_timeout))
       triggered_at = time.time()
       try:
           result = await asyncio.wait_for(self._fire(task_id, cfg), timeout=to)
           _record_run(self.runs_path, task_id, cfg.get("name", task_id),
                       triggered_at, time.time(), "success", result or "")
           cfg["last_run_at"] = time.time()
           cfg["last_run_status"] = "success"
       except asyncio.TimeoutError:
           _record_run(self.runs_path, task_id, cfg.get("name", task_id),
                       triggered_at, time.time(), "timeout", "")
           cfg["last_run_at"] = time.time()
           cfg["last_run_status"] = "timeout"
           log.warning("task %s timed out after %ds", task_id, to)
       except Exception as exc:
           _record_run(self.runs_path, task_id, cfg.get("name", task_id),
                       triggered_at, time.time(), "error", str(exc))
           cfg["last_run_at"] = time.time()
           cfg["last_run_status"] = "error"
           log.exception("task %s failed", task_id)
       finally:
           async with self._mutex:
               _save_tasks_atomic(self.tasks_path, self._tasks)
   ```
2. `_fire` 占位先返回 prompt(Task 9 完整实现):

   ```python
   async def _fire(self, task_id: str, cfg: dict) -> str:
       """Default agent execution. Task 9 will replace with real routing. / Task 9 替换为完整调度。"""
       result = await self.agent_fn(cfg.get("prompt", ""), {"task_id": task_id})
       await self.output_fn(cfg.get("output_to", ""), cfg.get("name", task_id), result or "")
       return result or ""
   ```
3. 测试 `tests/test_scheduler_delay.py`:

   ```python
   # tests/test_scheduler_delay.py
   # Delay loop end-to-end with 0.1s real sleep / delay 任务端到端 0.1s 真实 sleep
   import asyncio, json, pytest, time
   from feishu_happy.scheduler import LocalScheduler

   @pytest.mark.asyncio
   async def test_delay_fires_and_disables(tmp_path):
       """delay task fires once + one_shot → enabled=false / delay 触发后 one_shot 自动禁用。"""
       calls = []
       async def agent(prompt, ctx):
           calls.append(prompt)
           return "done"
       async def output(target, name, result):
           pass
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", agent, output, default_timeout=10)
       await s.add({
           "name":"r1","prompt":"hi",
           "trigger":{"type":"delay","delay_seconds":0},
           "output_to":"chat:c","one_shot":True,
       })
       await s.start()
       await asyncio.sleep(0.2)
       await s.stop()
       assert calls == ["hi"]
       assert s.list()[0]["enabled"] is False
       # 历史 1 条 success
       lines = (tmp_path/"r.jsonl").read_text().splitlines()
       assert len(lines) == 1
       assert json.loads(lines[0])["status"] == "success"
   ```
4. 跑 `pytest tests/test_scheduler_delay.py -q`。

---

## Task 6: cron task `_cron_loop` + croniter 触发

**Files:**
- `feishu_happy/scheduler.py`
- `tests/test_scheduler_cron.py` (新)

**Steps:**

1. 在 `LocalScheduler` 实现 `_cron_loop`(catch-up 留 Task 7):

   ```python
   async def _cron_loop(self, task_id: str, cfg: dict) -> None:
       """Recurring cron loop. / cron 循环。"""
       from datetime import datetime
       from croniter import croniter
       cron_expr = (cfg.get("trigger") or {}).get("cron", "0 * * * *")
       try:
           while True:
               # 用 datetime.now() 让 monkeypatch 可介入
               base = datetime.now()
               next_dt = croniter(cron_expr, base).get_next(datetime)
               delay = max(0.0, next_dt.timestamp() - time.time())
               await asyncio.sleep(delay)
               await self._fire_with_timeout(task_id, cfg)
       except asyncio.CancelledError:
           raise
       except Exception:
           log.exception("cron loop crashed: %s", task_id)
   ```
2. 测试 `tests/test_scheduler_cron.py`(用极小 sleep + 1 次循环退出):

   ```python
   # tests/test_scheduler_cron.py
   # Cron loop fires at next minute boundary / cron loop 触发测试
   import asyncio, pytest
   from feishu_happy.scheduler import LocalScheduler

   @pytest.mark.asyncio
   async def test_cron_fires_then_cancel(tmp_path, monkeypatch):
       """Patch asyncio.sleep to 0 so first fire happens immediately / 把 sleep 改 0 立刻触发。"""
       fired = []
       async def agent(prompt, ctx):
           fired.append(prompt)
           return "ok"
       async def output(target, name, result):
           pass
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", agent, output, default_timeout=5)

       real_sleep = asyncio.sleep
       async def fast_sleep(d):
           # 第一次 cron 间隔 → 0;后续真实 sleep 防止失控
           if d > 0.05:
               await real_sleep(0)
           else:
               await real_sleep(d)
       monkeypatch.setattr(asyncio, "sleep", fast_sleep)

       await s.add({
           "name":"hourly","prompt":"p",
           "trigger":{"type":"cron","cron":"* * * * *"},
           "output_to":"chat:c",
       })
       await s.start()
       # 给至少 1 次 fire 机会
       for _ in range(20):
           if fired:
               break
           await real_sleep(0.01)
       await s.stop()
       assert fired, "cron should have fired at least once"
   ```
3. 跑 `pytest tests/test_scheduler_cron.py -q`。

---

## Task 7: catch-up 逻辑(last_run_at < prev_fire 时立刻补一次)

**Files:**
- `feishu_happy/scheduler.py`
- `tests/test_scheduler_catchup.py` (新)

**Steps:**

1. 在 `_cron_loop` 入口、`while True` 之前加 catch-up:

   ```python
   async def _cron_loop(self, task_id: str, cfg: dict) -> None:
       from datetime import datetime
       from croniter import croniter
       cron_expr = (cfg.get("trigger") or {}).get("cron", "0 * * * *")
       try:
           # ── catch-up:last_run_at < prev_fire 则立刻补一次 ──
           last = cfg.get("last_run_at")
           if last:
               try:
                   prev_dt = croniter(cron_expr, datetime.now()).get_prev(datetime)
                   prev_ts = prev_dt.timestamp()
                   # 严格小于 → 漏跑;>= 则跳过
                   if last < prev_ts:
                       log.info("catch-up: task %s missed prev fire at %s", task_id, prev_dt)
                       await self._fire_with_timeout(task_id, cfg)
               except Exception as exc:
                   log.warning("catch-up check failed: %s", exc)
           while True:
               base = datetime.now()
               next_dt = croniter(cron_expr, base).get_next(datetime)
               delay = max(0.0, next_dt.timestamp() - time.time())
               await asyncio.sleep(delay)
               await self._fire_with_timeout(task_id, cfg)
       except asyncio.CancelledError:
           raise
   ```
2. 测试:

   ```python
   # tests/test_scheduler_catchup.py
   # Catch-up: last_run_at older than prev fire → fire once on start / 启动补跑测试
   import asyncio, pytest, time
   from feishu_happy.scheduler import LocalScheduler

   @pytest.mark.asyncio
   async def test_catchup_fires_when_last_run_too_old(tmp_path, monkeypatch):
       """last_run_at 1 hour ago + cron '* * * * *' → catch-up fires once / 一小时前的 last_run 应被补跑一次。"""
       fired = []
       async def agent(prompt, ctx):
           fired.append(prompt); return "ok"
       async def output(*a): pass

       # 写 tasks.json 模拟前次进程的状态:last_run_at 远早于 prev fire
       import json
       (tmp_path/"t.json").write_text(json.dumps([{
           "id":"t-1","name":"daily","enabled":True,
           "trigger":{"type":"cron","cron":"* * * * *"},
           "execution_mode":"agent","prompt":"catch","output_to":"chat:c",
           "last_run_at": time.time() - 3600,
       }]))

       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", agent, output)
       # 把 sleep 设很大,确保 fire 仅来自 catch-up,不来自 while 循环
       real = asyncio.sleep
       async def slow(d):
           if d > 0.05:
               await real(60)   # 等不到
           else:
               await real(d)
       monkeypatch.setattr(asyncio, "sleep", slow)

       await s.start()
       for _ in range(50):
           if fired: break
           await real(0.01)
       await s.stop()
       assert fired == ["catch"]

   @pytest.mark.asyncio
   async def test_no_catchup_when_recent(tmp_path, monkeypatch):
       """last_run_at >= prev fire → no catch-up / last_run 不老就不补跑。"""
       fired = []
       async def agent(p, c): fired.append(p); return "ok"
       async def output(*a): pass

       import json, time
       (tmp_path/"t.json").write_text(json.dumps([{
           "id":"t-1","name":"x","enabled":True,
           "trigger":{"type":"cron","cron":"* * * * *"},
           "execution_mode":"agent","prompt":"p","output_to":"chat:c",
           "last_run_at": time.time(),
       }]))
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", agent, output)
       real = asyncio.sleep
       async def slow(d):
           if d > 0.05: await real(60)
           else: await real(d)
       monkeypatch.setattr(asyncio, "sleep", slow)
       await s.start()
       await real(0.1)
       await s.stop()
       assert fired == []
   ```
3. 跑 `pytest tests/test_scheduler_catchup.py -q`。

---

## Task 8: timeout(asyncio.wait_for)单测

**Files:**
- `tests/test_scheduler_timeout.py` (新)

**Steps:**

1. 由于 `_fire_with_timeout` 已在 Task 5 写好,本任务只补单测:

   ```python
   # tests/test_scheduler_timeout.py
   # _fire_with_timeout records 'timeout' status / 超时分支测试
   import asyncio, json, pytest
   from feishu_happy.scheduler import LocalScheduler

   @pytest.mark.asyncio
   async def test_timeout_records_timeout_status(tmp_path):
       """agent_fn sleeps longer than timeout_seconds → status='timeout' / agent 卡住超时记录。"""
       async def slow_agent(p, c):
           await asyncio.sleep(5)
           return "should not reach"
       async def output(*a): pass

       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", slow_agent, output)
       tid = await s.add({
           "name":"to","prompt":"x",
           "trigger":{"type":"delay","delay_seconds":0},
           "output_to":"chat:c","timeout_seconds":1,"one_shot":True,
       })
       await s.start()
       # delay=0 + timeout=1s,等 1.5s 应该已经记 timeout
       await asyncio.sleep(1.5)
       await s.stop()
       lines = (tmp_path/"r.jsonl").read_text().splitlines()
       assert len(lines) == 1
       assert json.loads(lines[0])["status"] == "timeout"
       assert s.list()[0]["last_run_status"] == "timeout"
   ```
2. 跑 `pytest tests/test_scheduler_timeout.py -q`。

---

## Task 9: agent 执行 + output 路由整合(_fire 完整版)

**Files:**
- `feishu_happy/scheduler.py`
- `tests/test_scheduler_fire.py` (新)

**Steps:**

1. 用完整版替换 Task 5 的 `_fire` 占位:

   ```python
   async def _fire(self, task_id: str, cfg: dict) -> str:
       """Run agent_fn → route output. Only 'agent' mode supported in MVP-4. / 仅 agent 模式。"""
       mode = cfg.get("execution_mode", "agent")
       if mode != "agent":
           raise NotImplementedError(f"execution_mode={mode!r} not supported in MVP-4")
       prompt = cfg.get("prompt", "")
       output_to = cfg.get("output_to", "")
       task_name = cfg.get("name", task_id)
       # context 给 claude_runner.run_oneshot:用 __sched/<task_id> 隔离 thread
       context = {
           "task_id": task_id,
           "task_name": task_name,
           "thread_key": f"__sched/{task_id}",
           "source": "scheduler",
       }
       result = await self.agent_fn(prompt, context)
       try:
           await self.output_fn(output_to, task_name, result or "")
       except Exception:
           log.exception("output_fn failed for task %s", task_id)
       return result or ""
   ```
2. 测试 `tests/test_scheduler_fire.py`:

   ```python
   # tests/test_scheduler_fire.py
   # _fire calls agent_fn + output_fn with correct args / _fire 参数路由测试
   import pytest
   from feishu_happy.scheduler import LocalScheduler

   @pytest.mark.asyncio
   async def test_fire_passes_thread_key(tmp_path):
       """agent_fn should receive thread_key='__sched/<id>' / agent_fn 应拿到隔离 thread_key。"""
       captured = {}
       async def agent(prompt, ctx):
           captured["prompt"] = prompt
           captured["ctx"] = ctx
           return "RESULT"
       async def output(target, name, result):
           captured["out"] = (target, name, result)

       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", agent, output)
       tid = await s.add({"name":"n","prompt":"hello","output_to":"chat:cc",
                          "trigger":{"type":"cron","cron":"0 9 * * *"}})
       res = await s.run_once(tid)
       assert res == "RESULT"
       assert captured["prompt"] == "hello"
       assert captured["ctx"]["thread_key"] == f"__sched/{tid}"
       assert captured["out"] == ("chat:cc", "n", "RESULT")

   @pytest.mark.asyncio
   async def test_fire_rejects_non_agent_mode(tmp_path):
       """execution_mode='direct' should NotImplementedError in MVP-4 / direct 模式抛错。"""
       async def agent(p,c): return ""
       async def output(*a): pass
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", agent, output)
       tid = await s.add({"name":"x","execution_mode":"direct",
                          "trigger":{"type":"cron","cron":"* * * * *"},
                          "prompt":"","output_to":"chat:c"})
       with pytest.raises(NotImplementedError):
           await s.run_once(tid)
   ```
3. 跑 `pytest tests/test_scheduler_fire.py -q`。

---

## Task 10: 飞书 output 路由(`feishu_output_fn`,含 user: → p2p)

**Files:**
- `feishu_happy/feishu_sdk.py` (改:加 `open_p2p_chat`)
- `feishu_happy/scheduler.py` (加 `feishu_output_fn` 工厂)
- `tests/test_scheduler_output.py` (新)

**Steps:**

1. 在 `feishu_sdk.py` 加 `open_p2p_chat`(用 SDK 的 `im.v1.chat.create` 或 HTTP 调用,这里走 HTTP 简单):

   ```python
   # feishu_sdk.py 末尾追加
   def open_p2p_chat(client: lark.Client, open_id: str) -> str:
       """Create or open a P2P chat with given open_id, return chat_id.
       创建/打开 P2P 会话,返回 chat_id。失败返回空串。"""
       from lark_oapi.api.im.v1 import (
           CreateChatRequest, CreateChatRequestBody,
       )
       body = (
           CreateChatRequestBody.builder()
           .chat_mode("p2p")
           .user_id_list([open_id])
           .build()
       )
       req = (
           CreateChatRequest.builder()
           .user_id_type("open_id")
           .request_body(body)
           .build()
       )
       resp = client.im.v1.chat.create(req)
       if not resp.success():
           log.error("open_p2p_chat failed: %s %s", resp.code, resp.msg)
           return ""
       return getattr(resp.data, "chat_id", "") or ""
   ```
2. 在 `scheduler.py` 加 `feishu_output_fn` 工厂:

   ```python
   def feishu_output_fn(client) -> Callable[[str, str, str], Awaitable[None]]:
       """Build an output_fn that sends a blue card to chat:<id> or user:<open_id>.
       构造 output_fn:chat: 直发卡;user: 先 open_p2p_chat 再发卡。"""
       from feishu_happy import feishu_sdk
       _p2p_cache: dict[str, str] = {}

       async def _send(output_to: str, task_name: str, result: str) -> None:
           if not output_to or ":" not in output_to:
               log.warning("invalid output_to: %r", output_to)
               return
           kind, target = output_to.split(":", 1)
           title = f"⏰ {task_name}"
           body = (result or "(无内容)")[:2000]
           if kind == "chat":
               await asyncio.to_thread(
                   feishu_sdk.send_card, client, target, title, body, "blue"
               )
           elif kind == "user":
               chat_id = _p2p_cache.get(target)
               if not chat_id:
                   chat_id = await asyncio.to_thread(
                       feishu_sdk.open_p2p_chat, client, target
                   )
                   if chat_id:
                       _p2p_cache[target] = chat_id
               if chat_id:
                   await asyncio.to_thread(
                       feishu_sdk.send_card, client, chat_id, title, body, "blue"
                   )
               else:
                   log.warning("open_p2p_chat returned empty for %s", target)
           else:
               log.warning("unknown output_to kind: %s", kind)

       return _send
   ```
3. 测试 `tests/test_scheduler_output.py`:

   ```python
   # tests/test_scheduler_output.py
   # feishu_output_fn routes chat:/user: correctly / 输出路由测试
   import pytest
   from feishu_happy.scheduler import feishu_output_fn

   class FakeClient: pass

   @pytest.mark.asyncio
   async def test_chat_kind_calls_send_card(monkeypatch):
       """output_to=chat:cc → send_card with cc / chat: 直发。"""
       calls = []
       def fake_send(client, chat_id, title, content, color):
           calls.append((chat_id, title, color))
       monkeypatch.setattr("feishu_happy.feishu_sdk.send_card", fake_send)
       fn = feishu_output_fn(FakeClient())
       await fn("chat:cc", "晨报", "hi")
       assert calls == [("cc", "⏰ 晨报", "blue")]

   @pytest.mark.asyncio
   async def test_user_kind_opens_p2p_then_sends(monkeypatch):
       """output_to=user:ou → open_p2p_chat → send_card / user: 先 open_p2p。"""
       open_calls = []; send_calls = []
       def fake_open(client, oid):
           open_calls.append(oid); return "oc_p2p_xx"
       def fake_send(client, chat_id, title, content, color):
           send_calls.append((chat_id, title))
       monkeypatch.setattr("feishu_happy.feishu_sdk.open_p2p_chat", fake_open)
       monkeypatch.setattr("feishu_happy.feishu_sdk.send_card", fake_send)
       fn = feishu_output_fn(FakeClient())
       await fn("user:ou_aa", "提醒", "hi")
       await fn("user:ou_aa", "提醒", "hi2")  # 第二次走缓存
       assert open_calls == ["ou_aa"]
       assert send_calls == [("oc_p2p_xx","⏰ 提醒"),("oc_p2p_xx","⏰ 提醒")]

   @pytest.mark.asyncio
   async def test_invalid_output_to_no_crash(caplog):
       """Empty output_to logs warning, no crash / 空 output_to 仅告警。"""
       fn = feishu_output_fn(FakeClient())
       await fn("", "n", "x")
       assert any("invalid output_to" in r.message for r in caplog.records)
   ```
4. 跑 `pytest tests/test_scheduler_output.py -q`。

---

## Task 11: claude_runner.run_oneshot(独立 __sched/<task_id> thread)

**Files:**
- `feishu_happy/claude_runner.py`
- `tests/test_runner_oneshot.py` (新)

**Steps:**

1. 在 `claude_runner.py` 加模块级函数 `run_oneshot`(不复用用户 ClaudeRunner 实例,新建一个,session_id 从 `~/.feishu-happy/sched_sessions.json` 读写):

   ```python
   # claude_runner.py 末尾追加
   import json as _json
   from pathlib import Path as _Path

   _SCHED_SESSIONS_PATH = _Path.home() / ".feishu-happy" / "sched_sessions.json"

   def _load_sched_sessions() -> dict:
       try:
           if _SCHED_SESSIONS_PATH.exists():
               return _json.loads(_SCHED_SESSIONS_PATH.read_text(encoding="utf-8"))
       except Exception:
           pass
       return {}

   def _save_sched_sessions(data: dict) -> None:
       _SCHED_SESSIONS_PATH.parent.mkdir(parents=True, exist_ok=True)
       tmp = _SCHED_SESSIONS_PATH.with_suffix(".json.tmp")
       tmp.write_text(_json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
       tmp.replace(_SCHED_SESSIONS_PATH)

   async def run_oneshot(prompt: str, context: dict) -> str:
       """One-shot Claude run for scheduler. Isolated session per __sched/<task_id>.
       调度专用一次性执行;每个 __sched/<task_id> 独立 session,与用户 thread 不冲突。"""
       thread_key = context.get("thread_key") or f"__sched/{context.get('task_id','adhoc')}"
       sessions = _load_sched_sessions()
       session_id = sessions.get(thread_key)
       cwd = context.get("cwd") or DEFAULT_CWD
       runner = ClaudeRunner()
       try:
           final, _tools, new_sid = await runner.run(
               prompt=prompt, cwd=cwd, session_id=session_id,
           )
           if new_sid and new_sid != session_id:
               sessions[thread_key] = new_sid
               try:
                   _save_sched_sessions(sessions)
               except Exception:
                   log.warning("save sched sessions failed")
           return final or ""
       except Exception as exc:
           log.exception("run_oneshot failed: %s", thread_key)
           return f"ERROR: {exc}"
   ```
2. 测试 `tests/test_runner_oneshot.py`(mock `ClaudeRunner.run` 不真起子进程):

   ```python
   # tests/test_runner_oneshot.py
   # run_oneshot persists session per thread_key / run_oneshot 按 thread_key 持久化 session
   import pytest, json
   from feishu_happy import claude_runner

   @pytest.mark.asyncio
   async def test_run_oneshot_uses_thread_key_session(monkeypatch, tmp_path):
       """First run: no session_id → captured. Second run: session_id reused.
       首次 run 没 session;后续应复用上次保存的 session_id。"""
       monkeypatch.setattr(claude_runner, "_SCHED_SESSIONS_PATH", tmp_path/"s.json")
       seen = []
       class FakeRunner:
           async def run(self, prompt, cwd, session_id=None, **kw):
               seen.append(session_id)
               return ("hi", [], "sid-1")
       monkeypatch.setattr(claude_runner, "ClaudeRunner", FakeRunner)

       r1 = await claude_runner.run_oneshot("p", {"task_id":"t1","thread_key":"__sched/t1"})
       r2 = await claude_runner.run_oneshot("p2", {"task_id":"t1","thread_key":"__sched/t1"})
       assert r1 == "hi" and r2 == "hi"
       assert seen == [None, "sid-1"]
       data = json.loads((tmp_path/"s.json").read_text())
       assert data["__sched/t1"] == "sid-1"

   @pytest.mark.asyncio
   async def test_run_oneshot_isolates_tasks(monkeypatch, tmp_path):
       """Different task_id → different session / 不同 task_id 应不同 session。"""
       monkeypatch.setattr(claude_runner, "_SCHED_SESSIONS_PATH", tmp_path/"s.json")
       counter = {"n":0}
       class FakeRunner:
           async def run(self, prompt, cwd, session_id=None, **kw):
               counter["n"] += 1
               return ("ok", [], f"sid-{counter['n']}")
       monkeypatch.setattr(claude_runner, "ClaudeRunner", FakeRunner)

       await claude_runner.run_oneshot("p", {"task_id":"a","thread_key":"__sched/a"})
       await claude_runner.run_oneshot("p", {"task_id":"b","thread_key":"__sched/b"})
       data = json.loads((tmp_path/"s.json").read_text())
       assert data == {"__sched/a":"sid-1","__sched/b":"sid-2"}
   ```
3. 跑 `pytest tests/test_runner_oneshot.py -q`。

---

## Task 12: 命令 /schedule <cron> <prompt>

**Files:**
- `feishu_happy/task_commands.py` (新)
- `feishu_happy/commands.py` (改:`_LOCAL_CMDS` 注册新命令)
- `feishu_happy/message_handler.py` (改:`_handle_command` 路由到 task_commands)
- `tests/test_task_commands_schedule.py` (新)

**Steps:**

1. 新建 `feishu_happy/task_commands.py`:

   ```python
   """
   Task slash commands: /schedule /remind /tasks /cancel-task /run-task.
   Bot-side scheduler control commands. / 调度命令实现。
   """
   from __future__ import annotations
   import logging
   from feishu_happy.scheduler import LocalScheduler

   log = logging.getLogger("feishu_happy.task_commands")

   # 由 service.start() 注入的全局 scheduler 单例
   _scheduler: LocalScheduler | None = None

   def configure(scheduler: LocalScheduler) -> None:
       global _scheduler
       _scheduler = scheduler

   def _require() -> LocalScheduler | None:
       return _scheduler


   async def cmd_schedule(arg: str, chat_id: str) -> tuple[str, str, str]:
       """`/schedule <cron 5 字段> <prompt>` 创建 cron 任务。"""
       sched = _require()
       if not sched:
           return ("❌ 调度器未启用", "请检查 [scheduler] enabled 配置。", "red")
       parts = arg.strip().split(maxsplit=5)
       if len(parts) < 6:
           return ("❓ /schedule 用法",
                   "`/schedule <分> <时> <日> <月> <周> <prompt>`\n例:\n"
                   "`/schedule 0 9 * * * 看一眼我昨天 commit 整理要点`", "grey")
           # 注意:cron 5 字段 + prompt = 6 段
       cron_expr = " ".join(parts[:5])
       prompt = parts[5].strip()
       # 校验 cron
       try:
           from croniter import croniter
           if not croniter.is_valid(cron_expr):
               return ("❌ cron 表达式无效", f"`{cron_expr}` 不合法", "red")
       except Exception as exc:
           return ("❌ cron 校验失败", str(exc), "red")
       tid = await sched.add({
           "name": prompt[:30] or "定时任务",
           "trigger": {"type": "cron", "cron": cron_expr},
           "execution_mode": "agent",
           "prompt": prompt,
           "output_to": f"chat:{chat_id}",
       })
       return ("✅ 已创建 cron 任务",
               f"**ID**: `{tid}`\n**Cron**: `{cron_expr}`\n**Prompt**: {prompt}", "green")
   ```
2. `commands.py` 把 5 个新命令加进 `_LOCAL_CMDS`:

   ```python
   _LOCAL_CMDS = {
       # ... 旧的 ...
       "/schedule", "/remind", "/tasks", "/cancel-task", "/run-task",
   }
   ```

   `/help` 简版尾部加一句"`/schedule` `/remind` `/tasks` 定时任务相关"。
3. `message_handler.py` 的 `_handle_command` 在末尾添加调度分支(放在 `/threads` 块之后):

   ```python
   if cmd in ("/schedule", "/remind", "/tasks", "/cancel-task", "/run-task"):
       from feishu_happy import task_commands as tc
       if cmd == "/schedule":
           title, content, color = await tc.cmd_schedule(arg, chat_id)
       elif cmd == "/remind":
           title, content, color = await tc.cmd_remind(arg, chat_id)
       elif cmd == "/tasks":
           title, content, color = await tc.cmd_tasks(arg)
       elif cmd == "/cancel-task":
           title, content, color = await tc.cmd_cancel_task(arg)
       else:  # /run-task
           title, content, color = await tc.cmd_run_task(arg)
       await _send(title, content, color)
       return
   ```
4. 测试 `tests/test_task_commands_schedule.py`:

   ```python
   # tests/test_task_commands_schedule.py
   # /schedule command parses cron + prompt / /schedule 命令解析
   import pytest
   from feishu_happy import task_commands as tc
   from feishu_happy.scheduler import LocalScheduler

   async def _agent(p,c): return ""
   async def _out(*a): pass

   @pytest.mark.asyncio
   async def test_schedule_creates_cron_task(tmp_path):
       """`/schedule 0 9 * * * 早安` → 1 个 cron 任务,output_to=chat:<chat_id>。"""
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", _agent, _out)
       tc.configure(s)
       title, content, color = await tc.cmd_schedule("0 9 * * * 早安", "oc_test")
       assert color == "green"
       items = s.list()
       assert len(items) == 1
       assert items[0]["trigger"] == {"type":"cron","cron":"0 9 * * *"}
       assert items[0]["output_to"] == "chat:oc_test"
       assert items[0]["prompt"] == "早安"

   @pytest.mark.asyncio
   async def test_schedule_invalid_cron(tmp_path):
       """Bad cron → red error card / cron 不合法返回红色错误。"""
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", _agent, _out)
       tc.configure(s)
       _, _, color = await tc.cmd_schedule("not a cron 早安", "oc_t")
       assert color == "red"

   @pytest.mark.asyncio
   async def test_schedule_missing_args(tmp_path):
       """Missing prompt → grey usage card / 缺参数返回灰色用法。"""
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", _agent, _out)
       tc.configure(s)
       _, _, color = await tc.cmd_schedule("0 9 * * *", "oc_t")
       assert color == "grey"
   ```
5. 跑 `pytest tests/test_task_commands_schedule.py -q`。

---

## Task 13: 命令 /remind <duration> <prompt> + duration 解析

**Files:**
- `feishu_happy/task_commands.py` (加 `_parse_duration` + `cmd_remind`)
- `tests/test_task_commands_remind.py` (新)

**Steps:**

1. 在 `task_commands.py` 加 duration 解析 + `/remind`:

   ```python
   import re
   import time

   _DURATION_RE = re.compile(r"^(\d+)\s*([smhd])$", re.IGNORECASE)
   _UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

   def _parse_duration(s: str) -> int | None:
       """Parse '30s' / '5m' / '2h' / '3d' → seconds. 失败返回 None。"""
       if not s:
           return None
       m = _DURATION_RE.match(s.strip())
       if not m:
           return None
       n, unit = int(m.group(1)), m.group(2).lower()
       if n <= 0:
           return None
       return n * _UNITS[unit]


   async def cmd_remind(arg: str, chat_id: str) -> tuple[str, str, str]:
       """`/remind <duration> <prompt>` 创建 delay 任务,one_shot=True。"""
       sched = _require()
       if not sched:
           return ("❌ 调度器未启用", "", "red")
       parts = arg.strip().split(maxsplit=1)
       if len(parts) < 2:
           return ("❓ /remind 用法",
                   "`/remind <时长> <prompt>`\n时长例:`30s` / `5m` / `2h` / `3d`\n"
                   "例:`/remind 5m 提醒我喝水`", "grey")
       dur_str, prompt = parts[0], parts[1].strip()
       seconds = _parse_duration(dur_str)
       if not seconds:
           return ("❌ 时长格式错误",
                   f"`{dur_str}` 不识别。用 `30s` / `5m` / `2h` / `3d`。", "red")
       fire_at = time.time() + seconds
       tid = await sched.add({
           "name": prompt[:30] or "提醒",
           "trigger": {"type":"delay","delay_seconds":seconds,"fire_at":fire_at},
           "execution_mode": "agent",
           "prompt": prompt,
           "output_to": f"chat:{chat_id}",
           "one_shot": True,
       })
       return ("✅ 已设提醒",
               f"**ID**: `{tid}`\n**何时**: {dur_str} 后\n**内容**: {prompt}", "green")
   ```
2. 测试 `tests/test_task_commands_remind.py`:

   ```python
   # tests/test_task_commands_remind.py
   # /remind duration parsing + delay task / /remind 时长解析与 delay 任务创建
   import pytest, time
   from feishu_happy import task_commands as tc
   from feishu_happy.scheduler import LocalScheduler

   async def _ag(p,c): return ""
   async def _o(*a): pass

   @pytest.mark.parametrize("s,expect",[
       ("30s",30),("5m",300),("2h",7200),("3d",259200),
       ("0s",None),("xx",None),("",None),("5",None),("5min",None),
   ])
   def test_parse_duration(s,expect):
       """Parse various duration strings / 各种时长字符串解析。"""
       assert tc._parse_duration(s) == expect

   @pytest.mark.asyncio
   async def test_remind_creates_delay(tmp_path):
       """/remind 5m foo → delay task with fire_at ≈ now+300 / 创建 delay 任务。"""
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", _ag, _o)
       tc.configure(s)
       t0 = time.time()
       title, content, color = await tc.cmd_remind("5m 提醒我喝水", "oc_x")
       assert color == "green"
       items = s.list()
       assert len(items)==1
       trig = items[0]["trigger"]
       assert trig["type"]=="delay" and trig["delay_seconds"]==300
       assert abs(trig["fire_at"] - (t0+300)) < 5
       assert items[0]["one_shot"] is True

   @pytest.mark.asyncio
   async def test_remind_bad_duration(tmp_path):
       """Bad duration → red error / 错误时长返回红色。"""
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", _ag, _o)
       tc.configure(s)
       _,_,color = await tc.cmd_remind("xx prompt", "oc_x")
       assert color == "red"
   ```
3. 跑 `pytest tests/test_task_commands_remind.py -q`。

---

## Task 14: 命令 /tasks /cancel-task /run-task

**Files:**
- `feishu_happy/task_commands.py`
- `tests/test_task_commands_misc.py` (新)

**Steps:**

1. 在 `task_commands.py` 追加:

   ```python
   from datetime import datetime
   from croniter import croniter

   def _next_fire_str(cfg: dict) -> str:
       """Compute next trigger time for display / 计算下次触发显示串。"""
       if not cfg.get("enabled"):
           return "(已停用)"
       trig = cfg.get("trigger") or {}
       if trig.get("type") == "delay":
           fa = trig.get("fire_at")
           if fa:
               left = max(0, fa - time.time())
               return f"+{int(left)}s"
           return "(待触发)"
       try:
           nxt = croniter(trig.get("cron",""), datetime.now()).get_next(datetime)
           return nxt.strftime("%m-%d %H:%M")
       except Exception:
           return "(?)"


   async def cmd_tasks(arg: str = "") -> tuple[str, str, str]:
       """`/tasks` 列出全部任务。"""
       sched = _require()
       if not sched:
           return ("❌ 调度器未启用","","red")
       items = sched.list()
       if not items:
           return ("📋 任务列表","(暂无任务)","grey")
       lines = ["| ID | 名称 | 触发 | 下次 | last |", "|---|---|---|---|---|"]
       for t in items:
           trig = t.get("trigger",{})
           tt = trig.get("type","cron")
           desc = trig.get("cron") or f"+{trig.get('delay_seconds','?')}s"
           last = t.get("last_run_status","-")
           lines.append(f"| `{t['id']}` | {t.get('name','')[:20]} | {tt}:{desc} | "
                        f"{_next_fire_str(t)} | {last} |")
       return ("📋 任务列表","\n".join(lines),"blue")


   async def cmd_cancel_task(arg: str) -> tuple[str, str, str]:
       """`/cancel-task <id>` disable + 取消 loop。"""
       sched = _require()
       if not sched:
           return ("❌ 调度器未启用","","red")
       tid = arg.strip()
       if not tid:
           return ("❓ /cancel-task 用法","`/cancel-task <id>`","grey")
       ok = await sched.cancel(tid)
       if not ok:
           return ("ℹ️ 未找到", f"任务 `{tid}` 不存在","grey")
       return ("✅ 已取消", f"任务 `{tid}` 已停用","green")


   async def cmd_run_task(arg: str) -> tuple[str, str, str]:
       """`/run-task <id>` 立即触发一次。"""
       sched = _require()
       if not sched:
           return ("❌ 调度器未启用","","red")
       tid = arg.strip()
       if not tid:
           return ("❓ /run-task 用法","`/run-task <id>`","grey")
       result = await sched.run_once(tid)
       if result is None:
           return ("ℹ️ 未找到", f"任务 `{tid}` 不存在","grey")
       return ("✅ 已触发", f"任务 `{tid}` 输出:\n\n{(result or '(空)')[:500]}","green")
   ```
2. 测试:

   ```python
   # tests/test_task_commands_misc.py
   # /tasks /cancel-task /run-task / 三命令测试
   import pytest
   from feishu_happy import task_commands as tc
   from feishu_happy.scheduler import LocalScheduler

   async def _ag(p,c): return "RES"
   async def _o(*a): pass

   def _new(tmp_path):
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", _ag, _o)
       tc.configure(s); return s

   @pytest.mark.asyncio
   async def test_tasks_empty(tmp_path):
       _new(tmp_path)
       _, content, color = await tc.cmd_tasks("")
       assert color == "grey" and "暂无任务" in content

   @pytest.mark.asyncio
   async def test_tasks_lists_added(tmp_path):
       s = _new(tmp_path)
       await s.add({"name":"a","trigger":{"type":"cron","cron":"0 9 * * *"},"prompt":"p","output_to":"chat:c"})
       _, content, color = await tc.cmd_tasks("")
       assert color=="blue" and "0 9 * * *" in content

   @pytest.mark.asyncio
   async def test_cancel_task_unknown(tmp_path):
       _new(tmp_path)
       _,_,color = await tc.cmd_cancel_task("nope")
       assert color == "grey"

   @pytest.mark.asyncio
   async def test_cancel_task_ok(tmp_path):
       s = _new(tmp_path)
       tid = await s.add({"name":"a","trigger":{"type":"cron","cron":"* * * * *"},"prompt":"p","output_to":"chat:c"})
       _,_,color = await tc.cmd_cancel_task(tid)
       assert color=="green"
       assert s.list()[0]["enabled"] is False

   @pytest.mark.asyncio
   async def test_run_task_returns_result(tmp_path):
       s = _new(tmp_path)
       tid = await s.add({"name":"a","trigger":{"type":"cron","cron":"* * * * *"},"prompt":"p","output_to":"chat:c"})
       _, content, color = await tc.cmd_run_task(tid)
       assert color=="green" and "RES" in content
   ```
3. 跑 `pytest tests/test_task_commands_misc.py -q`。

---

## Task 15: service.start() 集成 LocalScheduler + agent_fn / output_fn 绑定 + ALLOWED_USER_IDS 绕过

**Files:**
- `feishu_happy/service.py`
- `feishu_happy/message_handler.py` (改:scheduler 来源消息绕过白名单——本 MVP 调度任务不经过 message_handler,只需文档说明)
- `tests/test_service_integration.py` (新)

**Steps:**

1. 在 `service.py` 顶部 import:

   ```python
   from feishu_happy import claude_runner, thread_router, task_commands
   from feishu_happy.scheduler import LocalScheduler, feishu_output_fn
   ```
2. `service.start()` 在构建 `_client` 之后、`cli.start()` 之前注入 scheduler:

   ```python
   # ── 6. 启动 LocalScheduler ──
   _scheduler: LocalScheduler | None = None
   if cfg.scheduler.enabled:
       loop = _get_loop()
       _scheduler = LocalScheduler(
           tasks_path=Path(cfg.scheduler.tasks_path),
           runs_path=Path(cfg.scheduler.runs_path),
           agent_fn=lambda prompt, ctx: claude_runner.run_oneshot(prompt, ctx),
           output_fn=feishu_output_fn(_client),
           default_timeout=cfg.scheduler.default_timeout_seconds,
       )
       task_commands.configure(_scheduler)
       asyncio.run_coroutine_threadsafe(_scheduler.start(), loop)
       log.info("LocalScheduler 已启动: tasks=%s runs=%s",
                cfg.scheduler.tasks_path, cfg.scheduler.runs_path)
   else:
       log.info("LocalScheduler 已禁用([scheduler] enabled=false)")
   ```
3. **ALLOWED_USER_IDS 绕过说明**:由于调度任务经 `agent_fn=run_oneshot` 直接驱动 Claude,不经过 `message_handler.handle_message`,`ALLOWED_USER_IDS` 检查物理上不会触发——配置态而非用户态,自然绕过。在 `task_commands.py` 文件顶部加注释说明:

   ```python
   """
   ...
   ALLOWED_USER_IDS bypass: scheduled tasks run through agent_fn → claude_runner.run_oneshot,
   which never enters message_handler.handle_message. Therefore the white-list gate is
   structurally bypassed, matching design §13 决策 6. / 调度任务不走 handle_message,自然绕过白名单。
   """
   ```

   并写一条结构性测试断言:`run_oneshot` 不调用 `set_allowed_users` 检查路径(验证物理隔离)。
4. 测试 `tests/test_service_integration.py`(纯结构测试,不真起 ws):

   ```python
   # tests/test_service_integration.py
   # service-level wiring tests (no real Feishu) / 结构集成测试
   import pytest
   from feishu_happy.scheduler import LocalScheduler, feishu_output_fn
   from feishu_happy import task_commands, claude_runner

   def test_feishu_output_fn_returns_callable():
       """factory returns awaitable callable / 工厂返回 awaitable callable。"""
       fn = feishu_output_fn(client=None)
       assert callable(fn)

   @pytest.mark.asyncio
   async def test_scheduled_task_bypasses_allowed_users(tmp_path, monkeypatch):
       """run_oneshot path never calls message_handler.handle_message
       → ALLOWED_USER_IDS gate is bypassed structurally.
       run_oneshot 路径不进 handle_message,白名单结构性绕过。"""
       monkeypatch.setattr(claude_runner, "_SCHED_SESSIONS_PATH", tmp_path/"s.json")
       called_handle = []
       from feishu_happy import message_handler
       async def fake_handle(*a, **kw): called_handle.append(1)
       monkeypatch.setattr(message_handler, "handle_message", fake_handle)

       class FakeRunner:
           async def run(self, prompt, cwd, session_id=None, **kw):
               return ("ok", [], "sid-1")
       monkeypatch.setattr(claude_runner, "ClaudeRunner", FakeRunner)

       async def out(*a): pass
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl",
                          agent_fn=claude_runner.run_oneshot, output_fn=out)
       tid = await s.add({"name":"x","prompt":"p","output_to":"chat:c",
                          "trigger":{"type":"cron","cron":"* * * * *"}})
       result = await s.run_once(tid)
       assert result == "ok"
       assert called_handle == [], "handle_message must NOT be called by scheduler"

   @pytest.mark.asyncio
   async def test_disabled_loop_exits_cleanly(tmp_path):
       """cancel a delay task → no asyncio task leak / cancel 后无泄漏 task。"""
       async def ag(p,c): return ""
       async def out(*a): pass
       s = LocalScheduler(tmp_path/"t.json", tmp_path/"r.jsonl", ag, out)
       tid = await s.add({"name":"x","prompt":"p","output_to":"chat:c",
                          "trigger":{"type":"delay","delay_seconds":99}})
       await s.start()
       assert tid in s._loops
       await s.cancel(tid)
       assert tid not in s._loops
       await s.stop()
   ```
5. 跑 `pytest tests/test_service_integration.py -q`。

---

## Task 16: 端到端冒烟(本地手测,非 pytest)

**Files:**
- 配置:`~/.config/feishu-happy/config.toml`(确保 `[scheduler] enabled = true`)
- 文档:`README.md` 加调度命令一节(可选,本 MVP 不强求)

**Steps:**

1. 启动 bot:`feishu-happy run`,观察日志 `LocalScheduler 已启动`。
2. 在飞书私聊 bot 发 `/remind 1m 提醒我休息`。
3. 验证立即收到绿色"✅ 已设提醒"卡片(带 ID + 1m 后)。
4. 等 ≈60 秒,应收到蓝色 `⏰ 提醒我休息` 卡片,内容来自 Claude。
5. 检查 `~/.feishu-happy/tasks.json`:任务 `enabled=false`(one_shot 自动停)。
6. 检查 `~/.feishu-happy/task_runs.jsonl`:1 行 `status=success`。
7. 发 `/schedule 0 9 * * * 早安` 创建一个 cron 任务,然后 `/tasks` 查列表,`/cancel-task <id>` 取消,`/tasks` 验证 enabled=false。

---

## 自审清单(实现完成时逐条勾)

- [ ] **调度任务 thread 隔离**:`__sched/<task_id>` 与用户 thread 不共享 — `tests/test_runner_oneshot.py` 验证 sessions 文件按 thread_key 索引 + `test_scheduler_fire.py::test_fire_passes_thread_key` 验证 ctx 注入
- [ ] **任务 disable 后 loop 正常退出**:`tests/test_service_integration.py::test_disabled_loop_exits_cleanly` 验证 `_loops` 字典清空,无 leak
- [ ] **tasks.json 损坏不停服 + 告警**:`tests/test_scheduler_store.py::test_load_corrupt_file_returns_empty` 验证返回 [] 且日志含 "corrupt"
- [ ] **catch-up 严格 last_run_at < prev_fire 才补**:`tests/test_scheduler_catchup.py` 双向 case(老的补、新的不补)
- [ ] **duration 解析错误返回友好错误**:`tests/test_task_commands_remind.py::test_remind_bad_duration` 验证红色错误卡,不抛异常
- [ ] **调度任务 ALLOWED_USER_IDS 绕过**:`tests/test_service_integration.py::test_scheduled_task_bypasses_allowed_users` 显式断言 `handle_message` 未被调用

## 不在本 MVP 范围(留 MVP-5+)

- `direct` execution_mode + `_interpolate` 模板替换
- mtime 热更新(`_watch_tasks_file`)
- MCP 工具 `schedule_task` / `delay_task` / `cancel_scheduled_task` / `list_scheduled_tasks`
- webhook / event trigger
- "明天 9 点 / 周一早上"中文自然语言时间解析(stretch:可选放 MVP-4 末尾)
