# feishu-happy

把 [Claude Code CLI](https://github.com/anthropics/claude-code) 接到飞书，在飞书里跟 Claude 对话写代码。

类比：[`happy`](https://happy.engineering) 是 Claude Code 的 web/desktop 前端；`feishu-happy` 就是飞书前端。

## 特性

- 飞书私聊 / 群聊 @ 机器人 → 自动转给本地 Claude Code CLI
- 多话题（thread）并行，引用某张卡片继续上一段对话
- 进度卡实时刷新工具调用，结果卡带文件 diff
- 支持图片输入（飞书图片 → 自动让 Claude Read）
- 内置 `/help` `/threads` `/cwd` `/model` `/permissions` `/memory` `/mcp` `/agents` `/hooks` 等命令
- 未知 `/xxx` 自动透传给 Claude（自动调用对应 skill）

## 前置依赖

1. **Claude Code CLI** —— 已登录、可在终端正常运行
   ```sh
   npm install -g @anthropic-ai/claude-code
   claude login
   ```
2. **Python 3.11+**
3. **飞书自建应用** —— 在 [开放平台](https://open.feishu.cn/app) 创建：
   - 启用「机器人」能力
   - 权限：`im:message`、`im:message:send_as_bot`、`im:resource`、`im:chat`、`im:message.group_at_msg`
   - 事件订阅：用「**长连接模式**」开启「接收消息 v2」事件（无需公网 webhook）
   - 把机器人加到要使用的群 / 私聊

## 安装

```sh
pipx install feishu-happy
```

或开发模式：

```sh
git clone https://github.com/liyijiang/feishu-happy
cd feishu-happy
pip install -e .
```

## 首次配置

```sh
feishu-happy setup
```

会交互式询问：
- 飞书 App ID / Secret
- 默认工作目录（Claude 跑命令的根路径）
- 允许 `/cwd` 切换的路径前缀（防越权）
- 白名单 open_id（留空 = 所有人可用）
- Claude 二进制路径（自动探测，找不到时手填）

配置写到 `~/.config/feishu-happy/config.toml`（权限 600）。

## 启动

前台运行（看日志）：
```sh
feishu-happy run
```

或后台运行：
```sh
nohup feishu-happy run > ~/.feishu-happy/service.log 2>&1 &
```

查看 / 停止：
```sh
feishu-happy status
feishu-happy stop
```

## 飞书里怎么用

### 内置命令

| 命令 | 作用 |
|---|---|
| `/help` | 命令列表 |
| `/help all` | 包含 TUI 不可用命令的完整说明 |
| `/new` | 开新话题（清空上下文）|
| `/stop` | 中止当前任务 |
| `/cwd <path>` | 切换工作目录 |
| `/status` | 查看当前会话状态 |
| `/threads` | 列出所有话题 |
| `/model [name]` | 查看 / 切换模型 |
| `/permissions list\|allow\|deny\|remove <rule>` | 修改 settings.json 权限 |
| `/memory list\|show\|remove <name>` | 查看项目记忆 |
| `/mcp` | 跑 `claude mcp list` |
| `/agents` | 列已配置的 agent |
| `/hooks` | 列 settings.json 的 hooks |
| `/release-notes` | Claude Code 版本 |

### 透传给 Claude（自动调用 skill）

任意 `/xxx` 没匹配本地命令的，原样发给 Claude。例如：

- `/goal 完成所有阶段并测试` —— 触发 goal skill
- `/loop 5m /babysit-prs` —— 定时跑某个命令
- `/init` —— 给当前项目生成 CLAUDE.md
- `/review` —— 代码审查
- `/find-skills <关键词>` —— 浏览所有可用 skill

### 引用消息

引用某张结果卡再发问题 → Bridge 自动把卡片内容作为上下文塞到下一轮 prompt 前面，话题指针也会切到那张卡所属的话题。

## 配置文件

`~/.config/feishu-happy/config.toml`：

```toml
[feishu]
app_id = "cli_xxx"
app_secret = "xxx"

[runtime]
claude_bin = "/opt/homebrew/bin/claude"
default_cwd = "/Users/me/work"
allowed_cwd_prefix = "/Users/me/work/"   # 留空表示不限制
max_timeout = 600
global_concurrency = 4

[access]
allowed_user_ids = ["ou_xxxx"]   # 留空表示所有人可用
```

## 日志

- 服务日志：stdout（建议 `nohup ... > log 2>&1`）
- 卡片 JSON 调试：`FEISHU_HAPPY_LOG_CARD_JSON=1`（仅失败时打）/ `=2`（每张都打）
- 话题持久化：`~/.feishu-happy/threads.json`

## 工作原理

```
飞书 WebSocket
   ↓ on_message
service.py (lark.ws.Client)
   ↓ asyncio.run_coroutine_threadsafe
message_handler.handle_message
   ↓ ThreadRouter.resolve（找到/新建话题）
   ↓ ClaudeRunner.run（subprocess: claude -p --output-format stream-json）
   ↓ 流式回调 → 进度卡 patch
   ↓ 结束 → 结果卡 reply
```

## License

MIT
