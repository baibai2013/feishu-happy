"""
配置加载 + 首次安装向导。

配置存放在 ~/.config/feishu-happy/config.toml（XDG_CONFIG_HOME 优先）。
首次启动若发现配置文件不存在，提示运行 `feishu-happy setup`。
"""
from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib  # Python ≥3.11
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore


CONFIG_DIR_NAME = "feishu-happy"
CONFIG_FILE_NAME = "config.toml"


def _xdg_config_home() -> Path:
    """遵循 XDG Base Directory：$XDG_CONFIG_HOME 或 ~/.config。"""
    val = os.environ.get("XDG_CONFIG_HOME")
    return Path(val).expanduser() if val else Path.home() / ".config"


def config_dir() -> Path:
    return _xdg_config_home() / CONFIG_DIR_NAME


def config_path() -> Path:
    return config_dir() / CONFIG_FILE_NAME


# ── 数据类 ────────────────────────────────────────────────────────────────────


@dataclass
class FeishuConfig:
    app_id: str
    app_secret: str


@dataclass
class RuntimeConfig:
    """运行时参数。"""

    # Claude Code CLI 二进制路径（自动探测，可被配置覆盖）
    claude_bin: str = ""
    # 默认工作目录（用户切换 cwd 的初始值）
    default_cwd: str = ""
    # 允许 /cwd 切换到的路径前缀；为空表示不限制（不推荐）
    allowed_cwd_prefix: str = ""
    # 单个 Claude 进程最长执行时间（秒）
    max_timeout: int = 600
    # 全局并发上限：同时跑的 Claude 进程数
    global_concurrency: int = 4


@dataclass
class AccessConfig:
    """访问控制：白名单"""

    # 允许使用 Bridge 的飞书 open_id 列表；为空表示不限制
    allowed_user_ids: list[str] = field(default_factory=list)


@dataclass
class OutboxConfig:
    """Claude session 结束后自动回发新生成图片/文件的策略.

    Auto-send policy after a Claude session ends:
    - images: image-channel re-upload (existing)
    - files:  non-image file-channel re-upload (MVP-3)
    """

    auto_send_images: bool = True
    max_images_per_session: int = 5
    auto_send_files: bool = False
    max_files_per_session: int = 3
    # exclude by ext (lower-case, with leading dot) for both image scan & file scan
    exclude_exts: list[str] = field(default_factory=lambda: [".pyc", ".log"])


@dataclass
class McpConfig:
    """MCP (Model Context Protocol) server toggle / MCP 工具服务器开关."""

    enabled: bool = True


@dataclass
class InboxConfig:
    """Feishu file ingest landing zone & GC policy / 飞书文件落盘 + GC 配置."""

    root: str = "~/.feishu-happy/inbox"
    inline_text_limit_kb: int = 8
    gc_max_age_days: int = 7
    gc_max_total_gb: int = 1

    def expanded_root(self) -> Path:
        """Expand ~ to absolute path / 展开 ~ 为绝对路径."""
        return Path(self.root).expanduser()


@dataclass
class Config:
    feishu: FeishuConfig
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    access: AccessConfig = field(default_factory=AccessConfig)
    outbox: OutboxConfig = field(default_factory=OutboxConfig)
    inbox: InboxConfig = field(default_factory=InboxConfig)
    mcp: McpConfig = field(default_factory=McpConfig)


# ── 加载 / 保存 ────────────────────────────────────────────────────────────────


def load(path: Path | None = None) -> Config:
    """读取并校验配置；缺字段抛 SystemExit 引导用户跑 setup。"""
    p = path or config_path()
    if not p.exists():
        raise SystemExit(
            f"❌ 未找到配置文件：{p}\n"
            f"请先运行 `feishu-happy setup` 完成初始化。"
        )
    with p.open("rb") as f:
        raw = tomllib.load(f)

    feishu_raw = raw.get("feishu") or {}
    if not feishu_raw.get("app_id") or not feishu_raw.get("app_secret"):
        raise SystemExit(
            f"❌ 配置文件 {p} 缺少 [feishu] app_id / app_secret，"
            f"请重新运行 `feishu-happy setup`。"
        )

    runtime_raw = raw.get("runtime") or {}
    access_raw = raw.get("access") or {}

    runtime = RuntimeConfig(
        claude_bin=runtime_raw.get("claude_bin") or _detect_claude_bin(),
        default_cwd=runtime_raw.get("default_cwd") or str(Path.home()),
        allowed_cwd_prefix=runtime_raw.get("allowed_cwd_prefix", ""),
        max_timeout=int(runtime_raw.get("max_timeout", 600)),
        global_concurrency=int(runtime_raw.get("global_concurrency", 4)),
    )

    access = AccessConfig(
        allowed_user_ids=list(access_raw.get("allowed_user_ids") or []),
    )

    outbox_raw = raw.get("outbox") or {}
    outbox = OutboxConfig(
        auto_send_images=bool(outbox_raw.get("auto_send_images", True)),
        max_images_per_session=int(outbox_raw.get("max_images_per_session", 5)),
        auto_send_files=bool(outbox_raw.get("auto_send_files", False)),
        max_files_per_session=int(outbox_raw.get("max_files_per_session", 3)),
        exclude_exts=list(outbox_raw.get("exclude_exts") or [".pyc", ".log"]),
    )

    inbox_raw = raw.get("inbox") or {}
    inbox = InboxConfig(
        root=str(inbox_raw.get("root") or "~/.feishu-happy/inbox"),
        inline_text_limit_kb=int(inbox_raw.get("inline_text_limit_kb", 8)),
        gc_max_age_days=int(inbox_raw.get("gc_max_age_days", 7)),
        gc_max_total_gb=int(inbox_raw.get("gc_max_total_gb", 1)),
    )

    mcp_raw = raw.get("mcp") or {}
    mcp = McpConfig(
        enabled=bool(mcp_raw.get("enabled", True)),
    )

    return Config(
        feishu=FeishuConfig(
            app_id=feishu_raw["app_id"],
            app_secret=feishu_raw["app_secret"],
        ),
        runtime=runtime,
        access=access,
        outbox=outbox,
        inbox=inbox,
        mcp=mcp,
    )


def save(cfg: Config, path: Path | None = None) -> Path:
    """简易 toml 写入器（不依赖外部库；只处理本配置 schema 的扁平结构）。"""
    p = path or config_path()
    p.parent.mkdir(parents=True, exist_ok=True)

    def _esc(s: str) -> str:
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'

    lines: list[str] = []
    lines.append("# feishu-happy 配置文件")
    lines.append("# 字段说明见 https://github.com/<repo>/blob/main/README.md")
    lines.append("")
    lines.append("[feishu]")
    lines.append(f"app_id = {_esc(cfg.feishu.app_id)}")
    lines.append(f"app_secret = {_esc(cfg.feishu.app_secret)}")
    lines.append("")
    lines.append("[runtime]")
    lines.append(f"claude_bin = {_esc(cfg.runtime.claude_bin)}")
    lines.append(f"default_cwd = {_esc(cfg.runtime.default_cwd)}")
    lines.append(f"allowed_cwd_prefix = {_esc(cfg.runtime.allowed_cwd_prefix)}")
    lines.append(f"max_timeout = {cfg.runtime.max_timeout}")
    lines.append(f"global_concurrency = {cfg.runtime.global_concurrency}")
    lines.append("")
    lines.append("[access]")
    if cfg.access.allowed_user_ids:
        items = ", ".join(_esc(x) for x in cfg.access.allowed_user_ids)
        lines.append(f"allowed_user_ids = [{items}]")
    else:
        lines.append("allowed_user_ids = []")
    lines.append("")
    lines.append("[outbox]")
    lines.append(f"auto_send_images = {str(cfg.outbox.auto_send_images).lower()}")
    lines.append(f"max_images_per_session = {cfg.outbox.max_images_per_session}")
    lines.append(f"auto_send_files = {str(cfg.outbox.auto_send_files).lower()}")
    lines.append(f"max_files_per_session = {cfg.outbox.max_files_per_session}")
    items = ", ".join(_esc(x) for x in cfg.outbox.exclude_exts)
    lines.append(f"exclude_exts = [{items}]")
    lines.append("")
    lines.append("[inbox]")
    lines.append(f"root = {_esc(cfg.inbox.root)}")
    lines.append(f"inline_text_limit_kb = {cfg.inbox.inline_text_limit_kb}")
    lines.append(f"gc_max_age_days = {cfg.inbox.gc_max_age_days}")
    lines.append(f"gc_max_total_gb = {cfg.inbox.gc_max_total_gb}")
    lines.append("")
    lines.append("[mcp]")
    lines.append(f"enabled = {str(cfg.mcp.enabled).lower()}")
    lines.append("")

    p.write_text("\n".join(lines), encoding="utf-8")
    # 仅本人可读（含 secret）
    try:
        p.chmod(0o600)
    except OSError:
        pass
    return p


# ── 自动探测 ──────────────────────────────────────────────────────────────────


def _detect_claude_bin() -> str:
    """探测 claude CLI 路径；找不到时报错让用户填。"""
    found = shutil.which("claude")
    if found:
        return found
    # 常见 Homebrew 路径兜底
    for candidate in ("/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if Path(candidate).is_file():
            return candidate
    return ""  # 留空，启动时会再次校验


# ── 首次向导 ─────────────────────────────────────────────────────────────────


def _ask(prompt: str, default: str = "", required: bool = False, secret: bool = False) -> str:
    """读单行输入；secret=True 时尝试 getpass。"""
    while True:
        suffix = f" [{default}]" if default else ""
        if secret:
            import getpass
            val = getpass.getpass(f"{prompt}{suffix}: ").strip()
        else:
            val = input(f"{prompt}{suffix}: ").strip()
        if not val and default:
            val = default
        if val or not required:
            return val
        print("  ↑ 此项必填，请重新输入。", file=sys.stderr)


def _ask_yes(prompt: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    while True:
        val = input(f"{prompt} [{d}]: ").strip().lower()
        if not val:
            return default
        if val in ("y", "yes"):
            return True
        if val in ("n", "no"):
            return False


def run_setup(force: bool = False) -> Config:
    """交互式向导：生成 / 覆盖 config.toml。"""
    p = config_path()
    if p.exists() and not force:
        if not _ask_yes(f"配置已存在于 {p}，是否覆盖？", default=False):
            print("已取消。如需查看当前配置：feishu-happy config show")
            sys.exit(0)

    print("\n📋 feishu-happy 初始化向导\n")
    print("需要先在飞书开放平台创建一个自建应用：")
    print("  https://open.feishu.cn/app")
    print("授予 IM 权限并启用「事件订阅 - 接收消息 v2」（长连接模式即可）。\n")

    app_id = _ask("飞书 App ID（cli_ 开头）", required=True)
    app_secret = _ask("飞书 App Secret", required=True, secret=True)

    print("\n📂 工作目录设置")
    default_cwd_guess = str(Path.home() / "work")
    if not Path(default_cwd_guess).is_dir():
        default_cwd_guess = str(Path.home())
    default_cwd = _ask("默认工作目录", default=default_cwd_guess, required=True)
    allowed_prefix = _ask(
        "允许 /cwd 切换的路径前缀（留空表示不限制，不推荐）",
        default=default_cwd,
    )

    print("\n👤 访问控制（白名单）")
    print("飞书 open_id 形如 ou_xxxxxxxx；多个用空格分隔；留空表示所有人可用。")
    raw_uids = _ask("允许使用的 open_id（空=不限）", default="")
    user_ids = [u for u in raw_uids.split() if u.strip()]

    claude_bin = _detect_claude_bin()
    if not claude_bin:
        print("\n⚠️  未在 PATH 找到 claude 命令。")
        claude_bin = _ask("claude 二进制路径", required=True)
    else:
        print(f"\n✓ 探测到 claude: {claude_bin}")

    cfg = Config(
        feishu=FeishuConfig(app_id=app_id, app_secret=app_secret),
        runtime=RuntimeConfig(
            claude_bin=claude_bin,
            default_cwd=default_cwd,
            allowed_cwd_prefix=allowed_prefix,
        ),
        access=AccessConfig(allowed_user_ids=user_ids),
    )
    saved = save(cfg)
    print(f"\n✅ 配置已保存到 {saved}")
    print("启动服务：feishu-happy run")
    return cfg


def show(path: Path | None = None) -> None:
    """打印当前配置（脱敏 secret）。"""
    p = path or config_path()
    if not p.exists():
        print(f"❌ 未找到配置文件：{p}")
        print("请先运行 `feishu-happy setup`。")
        sys.exit(1)
    cfg = load(p)
    print(f"# {p}\n")
    print("[feishu]")
    print(f"app_id = {cfg.feishu.app_id!r}")
    masked = (
        cfg.feishu.app_secret[:4] + "…" + cfg.feishu.app_secret[-2:]
        if len(cfg.feishu.app_secret) > 6 else "***"
    )
    print(f"app_secret = {masked!r}  # 已脱敏")
    print("\n[runtime]")
    print(f"claude_bin = {cfg.runtime.claude_bin!r}")
    print(f"default_cwd = {cfg.runtime.default_cwd!r}")
    print(f"allowed_cwd_prefix = {cfg.runtime.allowed_cwd_prefix!r}")
    print(f"max_timeout = {cfg.runtime.max_timeout}")
    print(f"global_concurrency = {cfg.runtime.global_concurrency}")
    print("\n[access]")
    print(f"allowed_user_ids = {cfg.access.allowed_user_ids}")
