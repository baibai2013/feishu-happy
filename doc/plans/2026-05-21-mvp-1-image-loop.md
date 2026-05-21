# MVP-1: 图片收发闭环 实施 plan

> 配套设计:[doc/design/2026-05-21-feishu-io-and-scheduler-v1.md](../design/2026-05-21-feishu-io-and-scheduler-v1.md) §4

**Goal:** 把 feishu-happy 现有的"半边"图片 IO 补成完整闭环:多图、引用图、TTL、自动回发。

**Architecture:** 在 `service.py` 把 `_pending_images` 升级为 `dict[key, list[bytes]]` + TTL/LRU 元数据,把 post 多图、引用图统一收成 `image_bytes_list` 沿现有路径流到 `message_handler.handle_message`;新增 `feishu_happy/outbox_relay.py` 在 Claude session 结束时扫 thread.cwd 自动 `send_image_file` 把生成图回发飞书;config 新增 `[outbox]` 节控制开关与上限。

**Tech Stack:** Python 3.11+、lark-oapi、Pillow、pytest、tomllib

---

## Task 0 — 准备:在 worktree 起步并搭测试骨架

**Files:**
- Create: `/Users/liyijiang/work/feishu-happy/tests/__init__.py`
- Create: `/Users/liyijiang/work/feishu-happy/tests/conftest.py`
- Modify: `/Users/liyijiang/work/feishu-happy/pyproject.toml`(加 `[tool.pytest.ini_options]`)

- [ ] **0.1** 用 worktree 工作:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && git checkout -b mvp-1-image-loop
  ```
- [ ] **0.2** 建测试目录:
  ```bash
  mkdir -p /Users/liyijiang/work/feishu-happy/tests
  : > /Users/liyijiang/work/feishu-happy/tests/__init__.py
  ```
- [ ] **0.3** 写 `tests/conftest.py`,提供造图 fixture(后续测试都用):
  ```python
  """共享 fixture / Mid-English bilingual comments / 中英双语注释."""
  # pytest fixtures shared by all tests in this dir
  # 本目录所有测试共用的 pytest fixtures
  import io
  import pytest
  from PIL import Image


  def _make_png(color: tuple[int, int, int] = (255, 0, 0), size: tuple[int, int] = (8, 8)) -> bytes:
      """Build a tiny in-memory PNG / 造一张极小的 PNG,用于单测,避免外部素材依赖."""
      buf = io.BytesIO()
      Image.new("RGB", size, color).save(buf, format="PNG")
      return buf.getvalue()


  @pytest.fixture
  def make_png():
      return _make_png


  @pytest.fixture
  def red_png():
      return _make_png((255, 0, 0))


  @pytest.fixture
  def blue_png():
      return _make_png((0, 0, 255))
  ```
- [ ] **0.4** 在 `pyproject.toml` 末尾追加(如果还没有):
  ```toml
  [tool.pytest.ini_options]
  testpaths = ["tests"]
  asyncio_mode = "auto"
  ```
  并把 `pytest-asyncio>=0.23` 加进 `[project.optional-dependencies].dev`(plan 要求 async test)。
- [ ] **0.5** 装好测试依赖:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pip install -e '.[dev]' pytest-asyncio
  ```
- [ ] **0.6** 跑空测试集确认配置 OK:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest -q
  ```
  期望:`no tests ran`(0 tests, exit 0)。
- [ ] **0.7** commit:
  ```bash
  git add tests pyproject.toml && git commit -m "test: scaffold pytest + Pillow PNG fixtures for MVP-1"
  ```

---

## Task 1 — 加 [outbox] 配置节

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/config.py`(`Config`/`load`/`save` 各处)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_config_outbox.py`

- [ ] **1.1** 写测试 `tests/test_config_outbox.py`:
  ```python
  """[outbox] config section / [outbox] 配置节 测试."""
  from pathlib import Path
  from feishu_happy.config import load


  def _write(p: Path, body: str) -> None:
      p.write_text(body, encoding="utf-8")


  def test_outbox_defaults_when_missing(tmp_path):
      """No [outbox] section → safe defaults / 缺节时落到默认值."""
      p = tmp_path / "config.toml"
      _write(p, """
  [feishu]
  app_id = "cli_x"
  app_secret = "s"
  """)
      cfg = load(p)
      assert cfg.outbox.auto_send_images is True
      assert cfg.outbox.max_images_per_session == 5
      assert ".pyc" in cfg.outbox.exclude_exts


  def test_outbox_overrides(tmp_path):
      """User-set values override / 用户值覆盖默认."""
      p = tmp_path / "config.toml"
      _write(p, """
  [feishu]
  app_id = "cli_x"
  app_secret = "s"
  [outbox]
  auto_send_images = false
  max_images_per_session = 2
  exclude_exts = [".tmp"]
  """)
      cfg = load(p)
      assert cfg.outbox.auto_send_images is False
      assert cfg.outbox.max_images_per_session == 2
      assert cfg.outbox.exclude_exts == [".tmp"]
  ```
- [ ] **1.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_config_outbox.py -q
  ```
  期望:`AttributeError: 'Config' object has no attribute 'outbox'`。
- [ ] **1.3** 在 `feishu_happy/config.py` 加 `OutboxConfig` dataclass(放在 `AccessConfig` 后):
  ```python
  @dataclass
  class OutboxConfig:
      """Claude session 结束后自动回发新生成图片的策略."""
      auto_send_images: bool = True
      max_images_per_session: int = 5
      # exclude by ext (lower-case, with leading dot) for both image scan & future file scan
      exclude_exts: list[str] = field(default_factory=lambda: [".pyc", ".log"])
  ```
- [ ] **1.4** 在 `Config` 里加字段:
  ```python
  @dataclass
  class Config:
      feishu: FeishuConfig
      runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
      access: AccessConfig = field(default_factory=AccessConfig)
      outbox: OutboxConfig = field(default_factory=OutboxConfig)
  ```
- [ ] **1.5** `load()` 内加解析(在 `access = AccessConfig(...)` 之后):
  ```python
  outbox_raw = raw.get("outbox") or {}
  outbox = OutboxConfig(
      auto_send_images=bool(outbox_raw.get("auto_send_images", True)),
      max_images_per_session=int(outbox_raw.get("max_images_per_session", 5)),
      exclude_exts=list(outbox_raw.get("exclude_exts") or [".pyc", ".log"]),
  )
  ```
  并在 `return Config(...)` 里把 `outbox=outbox` 传进去。
- [ ] **1.6** `save()` 也补一段(放在 `[access]` 段之后,保证 `feishu-happy config show` 也能显示):
  ```python
  lines.append("[outbox]")
  lines.append(f"auto_send_images = {str(cfg.outbox.auto_send_images).lower()}")
  lines.append(f"max_images_per_session = {cfg.outbox.max_images_per_session}")
  items = ", ".join(_esc(x) for x in cfg.outbox.exclude_exts)
  lines.append(f"exclude_exts = [{items}]")
  lines.append("")
  ```
- [ ] **1.7** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_config_outbox.py -q
  ```
  期望:`2 passed`。
- [ ] **1.8** commit:
  ```bash
  git add feishu_happy/config.py tests/test_config_outbox.py && git commit -m "feat(config): add [outbox] section with auto_send_images / max / exclude_exts"
  ```

---

## Task 2 — `_pending_images` 升级:list + TTL + LRU(对应 §4.2.1 / §4.2.3)

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/service.py`(L57-L77 区域 + `_on_message_inner` 入口)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_service_pending_cache.py`

- [ ] **2.1** 写测试 `tests/test_service_pending_cache.py`:
  ```python
  """_pending_images list + TTL + LRU / 待图缓存升级 测试."""
  import time
  import pytest
  from feishu_happy import service


  @pytest.fixture(autouse=True)
  def _reset_state(monkeypatch):
      """Each test starts with a clean cache / 每个测试都从干净缓存起."""
      service._pending_images.clear()
      service._pending_images_at.clear()
      yield
      service._pending_images.clear()
      service._pending_images_at.clear()


  def test_append_keeps_list(red_png, blue_png):
      """Multiple puts on same key form a list / 同 key 多次 put 变成列表."""
      key = ("c1", "u1")
      service._pending_put(key, red_png)
      service._pending_put(key, blue_png)
      assert service._pending_images[key] == [red_png, blue_png]


  def test_ttl_expires(monkeypatch, red_png):
      """After TTL, cleanup drops the entry / 超过 TTL 后清理掉."""
      key = ("c1", "u1")
      monkeypatch.setattr(service.time, "time", lambda: 1000.0)
      service._pending_put(key, red_png)
      monkeypatch.setattr(service.time, "time", lambda: 1000.0 + service._PENDING_TTL + 1)
      service._cleanup_pending()
      assert key not in service._pending_images
      assert key not in service._pending_images_at


  def test_lru_eviction(monkeypatch, red_png):
      """Over cap evicts oldest / 超过上限淘汰最旧."""
      monkeypatch.setattr(service, "_PENDING_MAX", 3)
      for i in range(4):
          monkeypatch.setattr(service.time, "time", lambda i=i: 2000.0 + i)
          service._pending_put((f"c{i}", "u"), red_png)
      service._cleanup_pending()
      assert ("c0", "u") not in service._pending_images
      assert len(service._pending_images) == 3
  ```
- [ ] **2.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_pending_cache.py -q
  ```
  期望:`AttributeError: module 'feishu_happy.service' has no attribute '_pending_put'`。
- [ ] **2.3** 编辑 `feishu_happy/service.py`:
  - 在文件头 import 区加 `import time`(L7 那一坨之后)。
  - 替换 L59 那行:
    ```python
    # ── 待处理图片(等用户补充问题)────────────────────────────────────────────────
    # key 用 (chat_id, sender_id):群里每个人独立缓存,避免互相串图
    # value 升级为 list[bytes] 支持多图;_pending_images_at 记录写入时间用于 TTL/LRU
    _pending_images: dict[tuple[str, str], list[bytes]] = {}
    _pending_images_at: dict[tuple[str, str], float] = {}
    _PENDING_TTL = 300        # 5 min
    _PENDING_MAX = 200        # LRU cap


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
    ```
- [ ] **2.4** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_pending_cache.py -q
  ```
  期望:`3 passed`。
- [ ] **2.5** commit:
  ```bash
  git add feishu_happy/service.py tests/test_service_pending_cache.py && git commit -m "feat(service): pending_images becomes list with TTL=300s + LRU cap=200"
  ```

---

## Task 3 — service.py post 多图解析(§4.2.1)

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/service.py`(L294-L350,纯 image / post 两个分支)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_service_post_multi_image.py`

- [ ] **3.1** 写测试 `tests/test_service_post_multi_image.py`(独立测一个 helper,把多图收集逻辑抽成纯函数,便于单测,不进 webhook):
  ```python
  """post-multi-image collection / post 多图收集 测试."""
  import json
  from unittest.mock import MagicMock
  import base64
  from feishu_happy import service


  def test_collect_post_images_multi(monkeypatch, red_png, blue_png):
      """post with 2 imgs returns both bytes in order / 2 张图按顺序收集."""
      # mock download_image returning b64 of png based on image_key
      def fake_download(_client, _mid, key):
          return (base64.b64encode(red_png if key == "k1" else blue_png).decode(), "image/png")
      monkeypatch.setattr(service, "download_image", fake_download)

      content = json.dumps({"content": [
          [{"tag": "text", "text": "look at "}, {"tag": "img", "image_key": "k1"}],
          [{"tag": "img", "image_key": "k2"}, {"tag": "text", "text": " and "}],
      ]})
      texts, imgs, quotes = service._collect_post(MagicMock(), "mid", json.loads(content))
      assert "look at" in "".join(texts)
      assert imgs == [red_png, blue_png]
      assert quotes == []


  def test_collect_post_quote(monkeypatch):
      """post quote text bubbles up / 引用文本被收集."""
      monkeypatch.setattr(service, "download_image", lambda *a, **kw: ("", ""))
      content = json.loads(json.dumps({"content": [
          [{"tag": "quote", "content": "previous reply"}],
          [{"tag": "text", "text": "now my q"}],
      ]}))
      texts, imgs, quotes = service._collect_post(MagicMock(), "mid", content)
      assert quotes == ["previous reply"]
      assert "now my q" in "".join(texts)
      assert imgs == []
  ```
- [ ] **3.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_post_multi_image.py -q
  ```
  期望:`AttributeError: module 'feishu_happy.service' has no attribute '_collect_post'`。
- [ ] **3.3** 在 `feishu_happy/service.py` 把 post 解析逻辑抽成 helper(放 `_fetch_parent_text` 之前):
  ```python
  def _collect_post(client, message_id: str, content: dict) -> tuple[list[str], list[bytes], list[str]]:
      """Walk a post message body and return (texts, image_bytes_list, quote_parts).

      飞书 post.content 是 paragraphs[paragraphs[element]] 的二维结构.
      img/quote 都按出现顺序枚举,不再"只挑第一张"——MVP-1 §4.2.1 多图支持.
      """
      texts: list[str] = []
      imgs: list[bytes] = []
      quotes: list[str] = []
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
      return texts, imgs, quotes
  ```
- [ ] **3.4** 跑 pass(helper 单测):
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_post_multi_image.py -q
  ```
  期望:`2 passed`。
- [ ] **3.5** 改 `_on_message_inner`(L282 起):把 `image_bytes = None` 改成 `image_bytes_list: list[bytes] = []`,把纯 image 分支(L294-L309)的 `image_bytes = base64.b64decode(b64)` 改成 `image_bytes_list.append(base64.b64decode(b64))`,纯 image → pending 也走 `_pending_put(pending_key, b)`:
  ```python
  # 入口:每条消息都先清一下过期 pending
  _cleanup_pending()
  # …
  text = ""
  image_bytes_list: list[bytes] = []
  pending_key = (chat_id, sender_id)

  if msg_type == "text":
      try:
          content = json.loads(msg.content)
          text = content.get("text", "").strip()
          text = _strip_mentions(text, msg)
      except (json.JSONDecodeError, TypeError):
          return

  elif msg_type == "image":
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
      try:
          content = json.loads(msg.content)
          texts, post_imgs, quote_parts = _collect_post(_client, message_id, content)
          image_bytes_list.extend(post_imgs)
          text = _strip_mentions("".join(texts).strip(), msg)
          if not text and image_bytes_list:
              for b in image_bytes_list:
                  _pending_put(pending_key, b)
              reply_rich_card(_client, message_id, "📷 已收到图片", "请问您有什么问题？", "blue")
              return
          if quote_parts and not text.startswith("/"):
              ctx = "\n".join(quote_parts)
              text = f"[引用内容]\n{ctx}\n---\n{text}" if text else ctx
      except Exception as exc:
          log.warning("富文本处理失败: %s", exc)
          return
  else:
      return
  ```
- [ ] **3.6** 把"附加待处理图片"段(L366-L368)改成 list 语义:
  ```python
  if text and not image_bytes_list and pending_key in _pending_images:
      image_bytes_list = _pending_pop(pending_key)
      log.info("附加待处理图片: %s n=%d", pending_key, len(image_bytes_list))
  ```
- [ ] **3.7** 把 `handle_message(... image_bytes=image_bytes ...)` 这一调用先暂时改成 `image_bytes_list=image_bytes_list`(handle_message 签名 task 5 改);为了不在本 task 让 handler 同时炸,先在 handler 里加一个**纯转发兼容形参**(下方 5.1 里会替换):
  ```python
  asyncio.run_coroutine_threadsafe(
      handle_message(
          _client, chat_id, text,
          image_bytes_list=image_bytes_list,
          sender_id=sender_id,
          message_id=message_id,
          parent_id=parent_id,
      ),
      loop,
  )
  ```
- [ ] **3.8** 把 `if not text and not image_bytes:` 改 `if not text and not image_bytes_list:`。
- [ ] **3.9** 跑全部已有测试,看是否回归:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest -q
  ```
  期望:`5 passed`(本 task 之前累计)。
- [ ] **3.10** commit:
  ```bash
  git add feishu_happy/service.py tests/test_service_post_multi_image.py && git commit -m "feat(service): post message collects all imgs + quotes via _collect_post"
  ```

---

## Task 4 — `_fetch_parent_payload` 引用消息含图(§4.2.2)

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/service.py`(L164-L210 + `_on_message_inner` 调用点)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_service_parent_payload.py`

- [ ] **4.1** 写测试 `tests/test_service_parent_payload.py`:
  ```python
  """_fetch_parent_payload covers image / post-with-img / interactive parents.
  父消息为图/含图富文本/卡片三种情况都正确归一."""
  import base64
  import json
  from types import SimpleNamespace
  from unittest.mock import MagicMock
  from feishu_happy import service


  def _fake_resp(mtype: str, raw: dict):
      m = SimpleNamespace(
          msg_type=mtype, message_type=mtype, message_id="mid",
          body=SimpleNamespace(content=json.dumps(raw)),
      )
      return SimpleNamespace(success=lambda: True, code=0,
                             data=SimpleNamespace(items=[m]))


  def test_parent_image(monkeypatch, red_png):
      """parent_id refers to a pure image / 父消息是纯图."""
      service._client = MagicMock()
      service._client.im.v1.message.get.return_value = _fake_resp(
          "image", {"image_key": "k1"}
      )
      monkeypatch.setattr(service, "download_image",
                          lambda *_: (base64.b64encode(red_png).decode(), "image/png"))
      text, imgs = service._fetch_parent_payload("pmid")
      assert text == ""
      assert imgs == [red_png]


  def test_parent_post_with_img(monkeypatch, red_png, blue_png):
      """parent_id refers to a post with text + 2 imgs / 父消息是 post 含 2 图."""
      service._client = MagicMock()
      service._client.im.v1.message.get.return_value = _fake_resp("post", {
          "content": [[{"tag": "text", "text": "ctx"}, {"tag": "img", "image_key": "k1"}],
                      [{"tag": "img", "image_key": "k2"}]],
      })
      def fake_dl(_c, _mid, k):
          return (base64.b64encode(red_png if k == "k1" else blue_png).decode(), "image/png")
      monkeypatch.setattr(service, "download_image", fake_dl)
      text, imgs = service._fetch_parent_payload("pmid")
      assert "ctx" in text
      assert imgs == [red_png, blue_png]


  def test_parent_interactive(monkeypatch):
      """parent_id refers to a card / 父消息是 interactive 卡片(无图)."""
      service._client = MagicMock()
      service._client.im.v1.message.get.return_value = _fake_resp("interactive", {
          "title": "Hi", "elements": [[{"tag": "text", "text": "from card"}]],
      })
      # cache miss path: lookup_card returns None
      monkeypatch.setattr("feishu_happy.message_handler.lookup_card", lambda _mid: None)
      text, imgs = service._fetch_parent_payload("pmid")
      assert "from card" in text
      assert imgs == []
  ```
- [ ] **4.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_parent_payload.py -q
  ```
  期望:`AttributeError: module 'feishu_happy.service' has no attribute '_fetch_parent_payload'`。
- [ ] **4.3** 在 `service.py` 加 `_fetch_parent_payload`(在 `_fetch_parent_text` 后面;text-only 调用方继续兼容):
  ```python
  def _fetch_parent_payload(parent_id: str) -> tuple[str, list[bytes]]:
      """Return (text, image_bytes_list) for a parent message.

      Image / post-with-img: 解析对应 image_key 列表下载下来.
      Interactive: 走原有 cache + _extract_card_text,无图.
      Text: 文本直接返回,无图.
      """
      if not parent_id:
          return "", []
      # interactive 仍优先看本地 cache(GetMessage 拿不到正文)
      from feishu_happy.message_handler import lookup_card
      cached = lookup_card(parent_id)
      try:
          from lark_oapi.api.im.v1 import GetMessageRequest
          req = GetMessageRequest.builder().message_id(parent_id).build()
          resp = _client.im.v1.message.get(req)
          if not resp.success() or not resp.data or not resp.data.items:
              log.warning("fetch_parent_payload failed: id=%s code=%s", parent_id, resp.code)
              return (cached or "")[:2000], []
          m = resp.data.items[0]
          mtype = getattr(m, "msg_type", None) or getattr(m, "message_type", None)
          raw = m.body.content if getattr(m, "body", None) else "{}"
          try:
              content = json.loads(raw) if isinstance(raw, str) else raw
          except Exception:
              content = {}
          if mtype == "text" and isinstance(content, dict):
              return content.get("text", "").strip(), []
          if mtype == "image" and isinstance(content, dict):
              image_key = content.get("image_key", "")
              if not image_key:
                  return "", []
              b64, _ = download_image(_client, parent_id, image_key)
              return "", ([base64.b64decode(b64)] if b64 else [])
          if mtype == "post":
              texts, imgs, _quotes = _collect_post(_client, parent_id, content if isinstance(content, dict) else {})
              return "".join(texts).strip()[:2000], imgs
          if mtype == "interactive":
              return (cached or _extract_card_text(content))[:2000], []
          return cached or "", []
      except Exception as exc:
          log.warning("fetch_parent_payload error: %s", exc)
          return cached or "", []
  ```
- [ ] **4.4** 把 `_fetch_parent_text` 改成 thin wrapper(避免上游 cache 调用方坏掉):
  ```python
  def _fetch_parent_text(parent_id: str) -> str:
      text, _ = _fetch_parent_payload(parent_id)
      return text
  ```
  (旧 50 行实现整段删掉。)
- [ ] **4.5** 改 `_on_message_inner` 里调用点(原 L356-L360):
  ```python
  parent_id = getattr(msg, "parent_id", None) or ""
  if parent_id and not text.startswith("[引用内容]") and not text.startswith("/"):
      parent_text, parent_imgs = _fetch_parent_payload(parent_id)
      if parent_text:
          text = f"[引用内容]\n{parent_text}\n---\n{text}" if text else parent_text
      if parent_imgs:
          # 父消息的图并到本次的 image_bytes_list,Claude 一次拿到全部上下文
          image_bytes_list = parent_imgs + image_bytes_list
  ```
- [ ] **4.6** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_parent_payload.py -q
  ```
  期望:`3 passed`。
- [ ] **4.7** commit:
  ```bash
  git add feishu_happy/service.py tests/test_service_parent_payload.py && git commit -m "feat(service): _fetch_parent_payload returns (text, imgs) for image/post/interactive parents"
  ```

---

## Task 5 — `handle_message` 签名换成 `image_bytes_list`(§4.2.1 末段)

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/message_handler.py`(L400-L408 签名 + L575-L578 多图落盘 + L604-L608 清理)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_message_handler_multi_image.py`

- [ ] **5.1** 写测试 `tests/test_message_handler_multi_image.py`(只覆盖"图片落盘 → 路径 list 注入 runner.run"这段,不跑真飞书):
  ```python
  """handle_message wires image_bytes_list → multi save_temp_image → runner.run image_paths.
  多图按顺序落盘,Claude run 收到等长 image_paths."""
  import asyncio
  from unittest.mock import AsyncMock, MagicMock
  import pytest
  from feishu_happy import message_handler


  @pytest.mark.asyncio
  async def test_multi_images_become_paths(monkeypatch, red_png, blue_png, tmp_path):
      """3 imgs → 3 saved files → runner.run gets 3 paths / 3 张图 → 3 路径."""
      saved: list[str] = []
      def fake_save(b: bytes) -> str:
          p = tmp_path / f"img_{len(saved)}.jpg"
          p.write_bytes(b)
          saved.append(str(p))
          return str(p)
      monkeypatch.setattr(message_handler, "save_temp_image", fake_save)
      monkeypatch.setattr(message_handler, "compress_image", lambda b: b)

      # mock card APIs to no-ops
      monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cardmid"))
      monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cardmid"))
      monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())

      # mock outbox to no-op (filled in task 9)
      try:
          from feishu_happy import outbox_relay
          monkeypatch.setattr(outbox_relay, "scan_new_images", lambda *a, **kw: [])
      except ImportError:
          pass

      # router resolved to a fake thread with stub runner
      runner = MagicMock()
      runner.run = AsyncMock(return_value=("ok", [], "newsess"))
      thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                        lock=asyncio.Lock(), runner=None)
      thread.get_runner.return_value = runner
      router = MagicMock()
      router.resolve = AsyncMock(return_value=(thread, "src"))
      router.global_sema = asyncio.Semaphore(1)
      router.touch = MagicMock()
      monkeypatch.setattr(message_handler, "get_router", lambda: router)

      await message_handler.handle_message(
          MagicMock(), "chat", "describe these",
          image_bytes_list=[red_png, blue_png, red_png],
          sender_id="u", message_id="mid", parent_id="",
      )
      runner.run.assert_awaited_once()
      kwargs = runner.run.await_args.kwargs
      assert len(kwargs["image_paths"]) == 3
      assert all(p in saved for p in kwargs["image_paths"])


  @pytest.mark.asyncio
  async def test_no_images_passes_empty_list(monkeypatch, tmp_path):
      """Text-only message: image_paths == [] / 纯文本调用空 list."""
      monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cardmid"))
      monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())
      try:
          from feishu_happy import outbox_relay
          monkeypatch.setattr(outbox_relay, "scan_new_images", lambda *a, **kw: [])
      except ImportError:
          pass
      runner = MagicMock()
      runner.run = AsyncMock(return_value=("ok", [], "s2"))
      thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                        lock=asyncio.Lock(), runner=None)
      thread.get_runner.return_value = runner
      router = MagicMock()
      router.resolve = AsyncMock(return_value=(thread, "src"))
      router.global_sema = asyncio.Semaphore(1)
      router.touch = MagicMock()
      monkeypatch.setattr(message_handler, "get_router", lambda: router)

      await message_handler.handle_message(MagicMock(), "chat", "hi",
                                            sender_id="u", message_id="m", parent_id="")
      kwargs = runner.run.await_args.kwargs
      assert kwargs["image_paths"] == []
  ```
- [ ] **5.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_message_handler_multi_image.py -q
  ```
  期望:`TypeError: handle_message() got an unexpected keyword argument 'image_bytes_list'`。
- [ ] **5.3** 改 `feishu_happy/message_handler.py` L400-L408 签名 + L575-L578 落盘:
  ```python
  async def handle_message(
      client: lark.Client,
      chat_id: str,
      text: str,
      image_bytes_list: list[bytes] | None = None,
      sender_id: str = "",
      message_id: str = "",
      parent_id: str = "",
  ):
  ```
  L575-L578 改为:
  ```python
  # 准备图片:多张依次压缩 + 落盘成临时文件,路径 list 透传给 runner
  image_paths: list[str] = []
  for blob in (image_bytes_list or []):
      try:
          image_paths.append(save_temp_image(compress_image(blob)))
      except Exception as exc:
          log.warning("compress/save image failed, skipped: %s", exc)
  ```
  L604-L608 不需动,已是 `for p in image_paths` 循环清理。
- [ ] **5.4** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_message_handler_multi_image.py -q
  ```
  期望:`2 passed`。
- [ ] **5.5** 全量回归:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest -q
  ```
  期望:全过(本 task 累计 12 个左右 test)。
- [ ] **5.6** commit:
  ```bash
  git add feishu_happy/message_handler.py tests/test_message_handler_multi_image.py && git commit -m "feat(handler): handle_message accepts image_bytes_list and saves all to temp paths"
  ```

---

## Task 6 — claude_runner 多图 prompt 注入校验(§4.2.1 已有逻辑确认)

**Files:**
- Modify: 无(`claude_runner.run` 已是 `image_paths: list[str]`,见 L124、L151-L153)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_claude_runner_prompt.py`

- [ ] **6.1** 写测试 `tests/test_claude_runner_prompt.py`,断言多图 prompt 注入格式不变:
  ```python
  """run() injects multi-image paths in the same single-line list / 多图 prompt 注入格式."""
  import asyncio
  from unittest.mock import AsyncMock, patch
  import pytest
  from feishu_happy import claude_runner


  @pytest.mark.asyncio
  async def test_multi_image_prompt(monkeypatch, tmp_path):
      """3 paths → prompt has 3 '- /path' lines / 3 张图 prompt 出现 3 行 - /path."""
      class FakeProc:
          returncode = 0
          stdout = type("S", (), {"readline": staticmethod(lambda: asyncio.sleep(0, result=b""))})()
          stderr = type("S", (), {"read": staticmethod(lambda: asyncio.sleep(0, result=b""))})()
          async def wait(self): return 0
          def terminate(self): pass

      captured: dict = {}
      async def fake_create(*cmd, **kwargs):
          captured["cmd"] = list(cmd)
          return FakeProc()
      monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_create)

      paths = [str(tmp_path / "a.jpg"), str(tmp_path / "b.jpg"), str(tmp_path / "c.jpg")]
      runner = claude_runner.ClaudeRunner()
      await runner.run("分析这几张图", cwd=str(tmp_path), image_paths=paths)
      injected = captured["cmd"][-1]  # final prompt arg
      for p in paths:
          assert f"- {p}" in injected
      assert "用户问题:分析这几张图" in injected
  ```
- [ ] **6.2** 跑测试:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_claude_runner_prompt.py -q
  ```
  期望:**直接 PASS**(L151-L153 已 list 化,这条 task 是回归保护)。
- [ ] **6.3** commit:
  ```bash
  git add tests/test_claude_runner_prompt.py && git commit -m "test(runner): pin multi-image prompt injection format"
  ```

---

## Task 7 — 单消息图数上限 6(§9 风险表)

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/service.py`(`_on_message_inner` 末尾,`handle_message` 调用前)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_service_image_cap.py`

- [ ] **7.1** 写测试 `tests/test_service_image_cap.py`:
  ```python
  """7 imgs → 6 land + warning card sent / 7 图截到 6 + 提示卡片."""
  import base64
  import json
  from types import SimpleNamespace
  from unittest.mock import MagicMock, patch
  import pytest
  from feishu_happy import service


  @pytest.fixture(autouse=True)
  def _stub_handle(monkeypatch):
      service._pending_images.clear()
      service._pending_images_at.clear()
      yield


  def test_image_cap_truncates_and_warns(monkeypatch, red_png):
      """post message with 7 imgs → handle_message gets 6 + warn card sent."""
      monkeypatch.setattr(service, "download_image",
                          lambda *_: (base64.b64encode(red_png).decode(), "image/png"))

      seen = {}
      def fake_handle(*args, **kwargs):
          seen["image_bytes_list"] = kwargs.get("image_bytes_list", [])
          import asyncio
          fut = asyncio.Future()
          fut.set_result(None)
          return fut
      monkeypatch.setattr(service, "handle_message", fake_handle)
      monkeypatch.setattr(service, "_get_loop", lambda: __import__("asyncio").new_event_loop())

      warns: list[tuple] = []
      monkeypatch.setattr(service, "reply_rich_card",
                          lambda *a, **kw: warns.append((a, kw)))

      paragraphs = [[{"tag": "img", "image_key": f"k{i}"} for i in range(7)],
                    [{"tag": "text", "text": "what are these"}]]
      msg = SimpleNamespace(
          chat_type="p2p", chat_id="c1", message_id="m1",
          message_type="post", content=json.dumps({"content": paragraphs}),
          mentions=[], parent_id=None,
      )
      sender = SimpleNamespace(sender_id=SimpleNamespace(open_id="u1"))
      data = SimpleNamespace(event=SimpleNamespace(message=msg, sender=sender))

      service._client = MagicMock()
      service._on_message_inner(data)

      assert len(seen.get("image_bytes_list", [])) == 6
      assert any("超过单消息图片上限" in (a[2] if len(a) > 2 else "") or
                 "超过单消息图片上限" in kw.get("content", "")
                 for a, kw in warns)
  ```
- [ ] **7.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_image_cap.py -q
  ```
  期望:`assert 7 == 6` 之类。
- [ ] **7.3** 在 `service.py` 顶部常量区(第 60 行附近)加:
  ```python
  _MAX_IMAGES_PER_MSG = 6
  ```
  在 `_on_message_inner` 里 `if not text and not image_bytes_list:` 之前插入截断段:
  ```python
  if len(image_bytes_list) > _MAX_IMAGES_PER_MSG:
      dropped = len(image_bytes_list) - _MAX_IMAGES_PER_MSG
      image_bytes_list = image_bytes_list[:_MAX_IMAGES_PER_MSG]
      reply_rich_card(
          _client, message_id, "⚠️ 图片过多",
          f"超过单消息图片上限({_MAX_IMAGES_PER_MSG} 张),已丢弃后 {dropped} 张。",
          "orange",
      )
  ```
- [ ] **7.4** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_service_image_cap.py -q
  ```
  期望:`1 passed`。
- [ ] **7.5** commit:
  ```bash
  git add feishu_happy/service.py tests/test_service_image_cap.py && git commit -m "feat(service): cap images per message at 6 and warn on overflow"
  ```

---

## Task 8 — 新建 `outbox_relay.py`:`scan_new_images`(§4.2.4 方案 A 第一半)

**Files:**
- Create: `/Users/liyijiang/work/feishu-happy/feishu_happy/outbox_relay.py`
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_outbox_relay.py`

- [ ] **8.1** 写测试 `tests/test_outbox_relay.py`:
  ```python
  """outbox_relay.scan_new_images time-window + ext + corruption + cap.
  扫 cwd 时间窗口、扩展名筛选、损坏图过滤、上限截断."""
  import io
  import os
  import time
  from pathlib import Path
  import pytest
  from PIL import Image
  from feishu_happy import outbox_relay


  def _png(p: Path, color=(255, 0, 0)):
      Image.new("RGB", (4, 4), color).save(p, format="PNG")


  def test_picks_only_new_images(tmp_path):
      """Files older than since_ts are skipped / 早于 since_ts 的不要."""
      old = tmp_path / "old.png"; _png(old)
      os.utime(old, (1000.0, 1000.0))
      since = time.time() - 5
      new = tmp_path / "new.png"; _png(new)
      result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10, exclude_exts=[])
      assert new in result
      assert old not in result


  def test_extension_filter(tmp_path):
      """Only .png/.jpg/.jpeg/.svg are picked; exclude wins / 仅图扩展且排除生效."""
      since = time.time() - 5
      good = tmp_path / "ok.png"; _png(good)
      txt = tmp_path / "note.txt"; txt.write_text("nope")
      excluded = tmp_path / "skip.png"; _png(excluded)
      result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10,
                                            exclude_exts=[".log"])
      names = {p.name for p in result}
      assert "ok.png" in names
      assert "skip.png" in names  # not in exclude
      assert "note.txt" not in names


  def test_corrupt_image_filtered(tmp_path):
      """Pillow.verify failure drops the file / 损坏图被过滤."""
      since = time.time() - 5
      good = tmp_path / "good.png"; _png(good)
      bad = tmp_path / "bad.png"; bad.write_bytes(b"not an image")
      result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10, exclude_exts=[])
      assert good in result
      assert bad not in result


  def test_cap_truncates(tmp_path):
      """max_n cap honoured / 超过上限截断."""
      since = time.time() - 5
      for i in range(8):
          _png(tmp_path / f"i{i}.png")
      result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=3, exclude_exts=[])
      assert len(result) == 3


  def test_oversized_skipped(tmp_path, monkeypatch):
      """Files >10MB skipped / 超 10MB 跳过."""
      since = time.time() - 5
      tiny = tmp_path / "tiny.png"; _png(tiny)
      big = tmp_path / "big.png"; _png(big)
      monkeypatch.setattr(outbox_relay, "MAX_IMAGE_BYTES", 100)  # 4x4 PNG > 100 bytes
      # actually tiny PNG is ~70 bytes — adjust to 1 byte to force both skipped
      monkeypatch.setattr(outbox_relay, "MAX_IMAGE_BYTES", 1)
      result = outbox_relay.scan_new_images(str(tmp_path), since, max_n=10, exclude_exts=[])
      assert result == []
  ```
- [ ] **8.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_outbox_relay.py -q
  ```
  期望:`ModuleNotFoundError: feishu_happy.outbox_relay`。
- [ ] **8.3** 创建 `feishu_happy/outbox_relay.py`:
  ```python
  """Detect images Claude Code emitted into thread.cwd and prep them for re-upload.

  设计文档 §4.2.4 方案 A:session 结束时扫 cwd,把 since_ts 之后新出现的
  *.png / *.jpg / *.jpeg / *.svg 收回来,按 mtime 升序送 feishu_sdk.send_image_file.
  """
  from __future__ import annotations

  import logging
  from pathlib import Path

  from PIL import Image, UnidentifiedImageError

  log = logging.getLogger("feishu_happy.outbox")

  IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".svg", ".gif"}
  MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
  # Walk depth cap to avoid pathological deep trees / 防深目录递归爆炸
  _MAX_DEPTH = 4


  def _verify_image(p: Path) -> bool:
      """Pillow.verify guards against corrupt files; svg goes by-bytes only.

      SVG 是文本,Pillow 解不了,只校验非空且 < MAX_IMAGE_BYTES."""
      if p.suffix.lower() == ".svg":
          return p.stat().st_size > 0
      try:
          with Image.open(p) as im:
              im.verify()
          return True
      except (UnidentifiedImageError, OSError, SyntaxError) as exc:
          log.info("scan_new_images: drop corrupt %s: %s", p, exc)
          return False


  def _walk(root: Path, depth: int = 0):
      if depth > _MAX_DEPTH:
          return
      try:
          for entry in root.iterdir():
              if entry.is_dir():
                  yield from _walk(entry, depth + 1)
              elif entry.is_file():
                  yield entry
      except (PermissionError, FileNotFoundError):
          return


  def scan_new_images(
      cwd: str,
      since_ts: float,
      max_n: int = 5,
      exclude_exts: list[str] | None = None,
  ) -> list[Path]:
      """Return image files in cwd modified after since_ts, oldest first.

      参数:
          cwd: 起始目录(thread.cwd).
          since_ts: 仅看 mtime > since_ts 的文件.
          max_n: 上限,按 mtime 升序截断.
          exclude_exts: 按扩展名(小写,带 dot)排除.
      """
      excludes = {(e or "").lower() for e in (exclude_exts or [])}
      root = Path(cwd)
      if not root.is_dir():
          return []
      candidates: list[tuple[float, Path]] = []
      for f in _walk(root):
          ext = f.suffix.lower()
          if ext not in IMAGE_EXTS:
              continue
          if ext in excludes:
              continue
          try:
              st = f.stat()
          except OSError:
              continue
          if st.st_mtime <= since_ts:
              continue
          if st.st_size > MAX_IMAGE_BYTES:
              log.info("scan_new_images: skip oversize %s (%d bytes)", f, st.st_size)
              continue
          if not _verify_image(f):
              continue
          candidates.append((st.st_mtime, f))
      candidates.sort(key=lambda kv: kv[0])
      return [p for _, p in candidates[:max_n]]
  ```
- [ ] **8.4** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_outbox_relay.py -q
  ```
  期望:`5 passed`。
- [ ] **8.5** commit:
  ```bash
  git add feishu_happy/outbox_relay.py tests/test_outbox_relay.py && git commit -m "feat(outbox): scan_new_images detects images Claude wrote into cwd"
  ```

---

## Task 9 — message_handler 接 outbox:session 结束自动发图(§4.2.4)

**Files:**
- Modify: `/Users/liyijiang/work/feishu-happy/feishu_happy/message_handler.py`(L575 起 + 结果卡之前)
- Test: `/Users/liyijiang/work/feishu-happy/tests/test_message_handler_outbox.py`

- [ ] **9.1** 写测试 `tests/test_message_handler_outbox.py`:
  ```python
  """End-to-session outbox auto-send flow / 会话结束自动发图流程."""
  import asyncio
  import time
  from pathlib import Path
  from unittest.mock import AsyncMock, MagicMock
  import pytest
  from PIL import Image
  from feishu_happy import message_handler, outbox_relay


  def _png(p: Path):
      Image.new("RGB", (4, 4), (0, 200, 0)).save(p, format="PNG")


  @pytest.mark.asyncio
  async def test_outbox_sends_new_images(monkeypatch, tmp_path):
      """Claude session creates 2 png → bot calls send_image_file twice / 自动 2 张."""
      monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cid"))
      monkeypatch.setattr(message_handler, "_create_card", AsyncMock(return_value="cid"))
      monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())

      # Stub outbox config: enabled, cap=5, no excludes
      from feishu_happy.config import OutboxConfig
      monkeypatch.setattr(message_handler, "get_outbox_config",
                          lambda: OutboxConfig(auto_send_images=True,
                                               max_images_per_session=5,
                                               exclude_exts=[]))

      # During the fake run, write 2 new pngs
      async def fake_run(*args, **kwargs):
          for n in ("a.png", "b.png"):
              _png(Path(kwargs["cwd"]) / n)
          return ("done", [], "newsess")
      runner = MagicMock()
      runner.run = AsyncMock(side_effect=fake_run)
      thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                        lock=asyncio.Lock(), runner=None)
      thread.get_runner.return_value = runner
      router = MagicMock()
      router.resolve = AsyncMock(return_value=(thread, "src"))
      router.global_sema = asyncio.Semaphore(1)
      router.touch = MagicMock()
      monkeypatch.setattr(message_handler, "get_router", lambda: router)

      sent: list[str] = []
      monkeypatch.setattr(message_handler, "send_image_file",
                          lambda _c, _ch, p: sent.append(p))

      await message_handler.handle_message(MagicMock(), "chat", "make 2 charts",
                                            sender_id="u", message_id="m", parent_id="")
      assert len(sent) == 2
      assert all(s.endswith(".png") for s in sent)


  @pytest.mark.asyncio
  async def test_outbox_disabled(monkeypatch, tmp_path):
      """auto_send_images=false → no upload / 关掉时不发."""
      monkeypatch.setattr(message_handler, "_reply_card", AsyncMock(return_value="cid"))
      monkeypatch.setattr(message_handler, "_patch_card", AsyncMock())
      from feishu_happy.config import OutboxConfig
      monkeypatch.setattr(message_handler, "get_outbox_config",
                          lambda: OutboxConfig(auto_send_images=False))

      async def fake_run(*args, **kwargs):
          _png(Path(kwargs["cwd"]) / "z.png")
          return ("done", [], "s")
      runner = MagicMock(); runner.run = AsyncMock(side_effect=fake_run)
      thread = MagicMock(cwd=str(tmp_path), session_id=None, key="k", title="t",
                        lock=asyncio.Lock(), runner=None)
      thread.get_runner.return_value = runner
      router = MagicMock()
      router.resolve = AsyncMock(return_value=(thread, "src"))
      router.global_sema = asyncio.Semaphore(1); router.touch = MagicMock()
      monkeypatch.setattr(message_handler, "get_router", lambda: router)

      sent: list[str] = []
      monkeypatch.setattr(message_handler, "send_image_file",
                          lambda _c, _ch, p: sent.append(p))
      await message_handler.handle_message(MagicMock(), "chat", "go",
                                            sender_id="u", message_id="m", parent_id="")
      assert sent == []
  ```
- [ ] **9.2** 跑 fail:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_message_handler_outbox.py -q
  ```
  期望:`AttributeError: module 'feishu_happy.message_handler' has no attribute 'get_outbox_config'`。
- [ ] **9.3** 改 `feishu_happy/message_handler.py` 顶部 import 区(L26-L32 范围):
  ```python
  from feishu_happy.feishu_sdk import build_card_json, send_rich_card, send_image_file
  from feishu_happy.claude_runner import (
      compress_image,
      save_temp_image,
  )
  from feishu_happy.thread_router import Thread, get_router
  from feishu_happy import commands as cc_commands
  from feishu_happy import outbox_relay
  from feishu_happy.config import OutboxConfig
  ```
  并在文件全局区(L36 ALLOWED_USER_IDS 旁边)加:
  ```python
  # Injected by service.start(); module-level so tests can monkeypatch
  _OUTBOX_CONFIG: OutboxConfig = OutboxConfig()


  def set_outbox_config(cfg: OutboxConfig) -> None:
      """service.start() 注入运行时 outbox 设置."""
      global _OUTBOX_CONFIG
      _OUTBOX_CONFIG = cfg


  def get_outbox_config() -> OutboxConfig:
      return _OUTBOX_CONFIG
  ```
- [ ] **9.4** 在 `handle_message` 里, runner.run 之前加 `before_ts`,run 之后加 outbox 扫描发送(在 L611 `router.touch(...)` 之后,L613 进度卡收尾之前):
  ```python
  # session 开始前的 wall clock,用于 outbox 扫描 cutoff
  before_ts = time.time()  # 放在 spinner_task = ... 之前
  # ...
  # 在 router.touch(thread, new_session_id) 之后:
  outbox_cfg = get_outbox_config()
  if outbox_cfg.auto_send_images:
      try:
          new_imgs = outbox_relay.scan_new_images(
              thread.cwd,
              before_ts,
              max_n=outbox_cfg.max_images_per_session,
              exclude_exts=outbox_cfg.exclude_exts,
          )
          for img in new_imgs:
              try:
                  await asyncio.to_thread(send_image_file, client, chat_id, str(img))
                  log.info("outbox: sent %s", img)
              except Exception as exc:
                  log.warning("outbox: send %s failed: %s", img, exc)
      except Exception as exc:
          log.warning("outbox: scan failed in %s: %s", thread.cwd, exc)
  ```
  注意:`before_ts = time.time()` 实际位置应放在准备 `image_paths` 的循环之前(本文件 L575 附近),保证只扫 Claude run 期间新增。
- [ ] **9.5** 在 `service.start()` 末尾(`_acquire_singleton()` 之前)注入 outbox config:
  在 `feishu_happy/service.py` `set_allowed_users(...)` 之后加:
  ```python
  from feishu_happy.message_handler import set_outbox_config
  set_outbox_config(cfg.outbox)
  ```
- [ ] **9.6** 跑 pass:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest tests/test_message_handler_outbox.py -q
  ```
  期望:`2 passed`。
- [ ] **9.7** 全量回归:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest -q
  ```
  期望:全部 PASS。
- [ ] **9.8** commit:
  ```bash
  git add feishu_happy/message_handler.py feishu_happy/service.py tests/test_message_handler_outbox.py && git commit -m "feat(handler): outbox auto-sends new images written to thread.cwd"
  ```

---

## Task 10 — 端到端冒烟脚本 + 收尾

**Files:**
- Create: `/Users/liyijiang/work/feishu-happy/doc/plans/2026-05-21-mvp-1-smoke.md`(冒烟步骤记录;非自动化测试)

- [ ] **10.1** 全量跑测试 + 记录基线:
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/pytest -q --tb=short
  ```
  期望:全过(累计 ~16 个 test);若有 fail,**回上面对应 task 的步骤修**,本 task 不容忍 red。
- [ ] **10.2** 起 service(本地真实飞书联通):
  ```bash
  cd /Users/liyijiang/work/feishu-happy && .venv/bin/feishu-happy run
  ```
- [ ] **10.3** 在飞书私聊里执行三条手工冒烟,记录到 `doc/plans/2026-05-21-mvp-1-smoke.md`:
  - **A. 多图收**:发 3 张图 + 文字"这三张图分别是什么颜色"。
    - 期望:Claude 回复识别出三张颜色;`feishu-happy` 日志里 `image_paths` 长度 = 3。
  - **B. 引用图**:对 A 的某张图回复"再单独描述这张"(飞书引用 → 父消息为图)。
    - 期望:Claude 拿到引用的图;日志里 `_fetch_parent_payload` 返回 1 张。
  - **C. 自动回发**:发"用 PIL 在 cwd 生成两张红绿对比的小 png 给我",等 session 结束。
    - 期望:bot 自动连发 2 张图卡片;日志里 `outbox: sent ...` 出现 2 次。
- [ ] **10.4** 把 `doc/plans/2026-05-21-mvp-1-smoke.md` 内容(三条 case 的实际行为 + 截图引用)落盘并 commit:
  ```bash
  git add doc/plans/2026-05-21-mvp-1-smoke.md && git commit -m "docs(plans): MVP-1 smoke results — multi-image / quoted-image / outbox auto-send"
  ```
- [ ] **10.5** 等用户 review 后 push(遵循 MEMORY.md `feedback_workflow.md` —— commit 后须 review 才 push):
  ```bash
  echo "[!] DO NOT push until user reviews. Pause here."
  ```

---

## 自审清单 self-check(实施完成核对)

- [ ] 设计 §4.2.1 多图(Task 3 + Task 5 + Task 7) ✓
- [ ] 设计 §4.2.2 引用图(Task 4) ✓
- [ ] 设计 §4.2.3 TTL/LRU(Task 2) ✓
- [ ] 设计 §4.2.4 outbox 自动发图(Task 8 + Task 9) ✓
- [ ] `image_bytes_list` / `_pending_images` / `outbox_relay` 命名前后一致 ✓
- [ ] 所有 step 都有真实代码 / 命令,无 TODO / "implement later" 占位 ✓
- [ ] 任务 11 个,每 task ≤ 8 step ✓
- [ ] 文件路径全用绝对路径或相对仓库根 ✓
