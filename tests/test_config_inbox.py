"""[inbox] config section / [inbox] 配置节 测试."""
# Verify inbox section parsing: defaults, override, save round-trip, ~ expansion
# 验证 inbox 节解析:默认值 / 用户覆盖 / save() 往返一致 / ~ 展开
from pathlib import Path

from feishu_happy.config import Config, FeishuConfig, InboxConfig, load, save


def _write(p: Path, body: str) -> None:
    p.write_text(body, encoding="utf-8")


def test_inbox_default(tmp_path):
    """No [inbox] section -> safe defaults / 缺节时落到默认值."""
    p = tmp_path / "config.toml"
    _write(p, """
[feishu]
app_id = "cli_x"
app_secret = "s"
""")
    cfg = load(p)
    assert cfg.inbox.root == "~/.feishu-happy/inbox"
    assert cfg.inbox.inline_text_limit_kb == 8
    assert cfg.inbox.gc_max_age_days == 7
    assert cfg.inbox.gc_max_total_gb == 1


def test_inbox_override(tmp_path):
    """User-set values override / 用户值覆盖默认."""
    p = tmp_path / "config.toml"
    _write(p, """
[feishu]
app_id = "cli_x"
app_secret = "s"
[inbox]
root = "/custom/inbox"
inline_text_limit_kb = 16
gc_max_age_days = 14
gc_max_total_gb = 2
""")
    cfg = load(p)
    assert cfg.inbox.root == "/custom/inbox"
    assert cfg.inbox.inline_text_limit_kb == 16
    assert cfg.inbox.gc_max_age_days == 14
    assert cfg.inbox.gc_max_total_gb == 2


def test_inbox_round_trip(tmp_path):
    """save() then load() preserves values / 往返一致."""
    p = tmp_path / "config.toml"
    cfg = Config(
        feishu=FeishuConfig(app_id="cli_x", app_secret="s"),
        inbox=InboxConfig(
            root="/x/inbox",
            inline_text_limit_kb=12,
            gc_max_age_days=3,
            gc_max_total_gb=4,
        ),
    )
    save(cfg, p)
    cfg2 = load(p)
    assert cfg2.inbox.root == "/x/inbox"
    assert cfg2.inbox.inline_text_limit_kb == 12
    assert cfg2.inbox.gc_max_age_days == 3
    assert cfg2.inbox.gc_max_total_gb == 4


def test_inbox_root_expanded():
    """~ in root expands to absolute path / ~ 展开为绝对路径."""
    cfg = InboxConfig(root="~/feishu-happy-test")
    expanded = cfg.expanded_root()
    assert isinstance(expanded, Path)
    assert expanded.is_absolute()
    assert "~" not in str(expanded)
