"""service.start() schedules inbox GC task / service.start 启动 GC 测试.

Verify start() integrates inbox_store correctly:
- inbox_store.configure() called once with cfg.inbox values / configure 注入 cfg.inbox
- run_coroutine_threadsafe scheduled gc_loop() coroutine on background loop
  / run_coroutine_threadsafe 把 gc_loop() 投到后台 loop
- ~ in cfg.inbox.root expands to absolute path / ~ 展开成绝对路径
"""
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from feishu_happy import service, inbox_store
from feishu_happy.config import (
    Config, FeishuConfig, RuntimeConfig, AccessConfig, OutboxConfig, InboxConfig,
)


def _build_cfg(inbox_root: str = "~/.feishu-happy/inbox-test") -> Config:
    """Minimal Config with inbox root override / 构造最小 Config."""
    return Config(
        feishu=FeishuConfig(app_id="aid", app_secret="asec"),
        runtime=RuntimeConfig(),
        access=AccessConfig(),
        outbox=OutboxConfig(),
        inbox=InboxConfig(root=inbox_root),
    )


def _stub_start_chain(monkeypatch):
    """Patch out heavy bits so start() exits immediately.

    打桩重活,让 start() 进 finally 立刻退出."""
    # client builder
    monkeypatch.setattr(service, "_make_client", lambda: MagicMock())
    # singleton lock — no-op
    monkeypatch.setattr(service, "_acquire_singleton", lambda: None)
    monkeypatch.setattr(service, "_release_singleton", lambda: None)

    # ws.Client.start raises so the blocking loop quits / 让 ws 阻塞循环立刻结束
    fake_cli = MagicMock()
    fake_cli.start.side_effect = KeyboardInterrupt
    monkeypatch.setattr(service.lark.ws, "Client", lambda *a, **kw: fake_cli)


def test_start_schedules_gc_task(monkeypatch):
    """start() calls inbox_store.configure once + schedules gc_loop() coro.

    start 调一次 configure,把 gc_loop() 投到后台 loop。"""
    _stub_start_chain(monkeypatch)

    cfg_calls: list[dict] = []

    def fake_configure(**kw):
        cfg_calls.append(kw)
    monkeypatch.setattr(inbox_store, "configure", fake_configure)

    rcs_calls: list = []

    def fake_rcs(coro, _loop):
        rcs_calls.append(coro)
        if hasattr(coro, "close"):
            coro.close()
        return MagicMock()
    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe", fake_rcs)
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())

    cfg = _build_cfg()
    with pytest.raises(KeyboardInterrupt):
        service.start(cfg)

    assert len(cfg_calls) == 1
    kw = cfg_calls[0]
    # All 4 inbox knobs forwarded / 4 个旋钮都传过去
    assert kw["root"] == Path(cfg.inbox.root).expanduser()
    assert kw["inline_text_limit_kb"] == cfg.inbox.inline_text_limit_kb
    assert kw["gc_max_age_days"] == cfg.inbox.gc_max_age_days
    assert kw["gc_max_total_gb"] == cfg.inbox.gc_max_total_gb

    # gc_loop coroutine investedinto loop / gc_loop coroutine 入了 loop
    assert len(rcs_calls) >= 1
    # Coroutine name should be gc_loop / 应该是 gc_loop 协程
    assert any(getattr(c, "__name__", "") == "gc_loop"
               or (hasattr(c, "cr_code") and c.cr_code.co_name == "gc_loop")
               for c in rcs_calls)


def test_configure_root_expanduser(monkeypatch):
    """cfg.inbox.root with ~ → INBOX_ROOT becomes absolute (no ~) / ~ 展开."""
    _stub_start_chain(monkeypatch)
    monkeypatch.setattr(service.asyncio, "run_coroutine_threadsafe",
                        lambda coro, _l: (coro.close() if hasattr(coro, "close") else None) or MagicMock())
    monkeypatch.setattr(service, "_get_loop", lambda: MagicMock())

    cfg = _build_cfg(inbox_root="~/.feishu-happy/inbox-test-xyz")
    with pytest.raises(KeyboardInterrupt):
        service.start(cfg)

    # After start, INBOX_ROOT should be an absolute path with no '~'
    # start 完成后 INBOX_ROOT 应是不含 ~ 的绝对路径
    assert "~" not in str(inbox_store.INBOX_ROOT)
    assert inbox_store.INBOX_ROOT.is_absolute()
    assert "inbox-test-xyz" in str(inbox_store.INBOX_ROOT)
