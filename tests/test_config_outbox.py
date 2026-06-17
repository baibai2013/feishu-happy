"""[outbox] config section / [outbox] 配置节 测试."""
# Verify outbox section parsing with default and override
# 验证 outbox 节解析的默认值和用户覆盖
from pathlib import Path
from feishu_happy.config import load


def _write(p: Path, body: str) -> None:
    p.write_text(body, encoding="utf-8")


def test_outbox_defaults_when_missing(tmp_path):
    """No [outbox] section -> safe defaults / 缺节时落到默认值."""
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
