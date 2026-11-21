# agent-policy

把“必须遵守”的约束做成策略文件，用一个钩子进程统一执行。

- **一个入口**：只注册 `PreToolUse` / `PostToolUse` / `Stop` 三个钩子，全部指向 `scripts/policy.py`；
- **一份配置**：项目根 `agent-policy.toml`，规则可 review、可测试；
- **确定性执行**：`deny` / `ask` 不依赖模型自觉；`run` 在动作后跑现有校验脚本；
- **零依赖**：只用 Python 3.11+ 标准库（`tomllib`）。

## 快速开始

### 作为 Claude Code 插件

1. 启用本插件（marketplace 里是 `agent-policy`）；
2. `/policy init` 生成 `agent-policy.toml`；
3. 按需追加规则，然后 `/policy check --strict`、`/policy test`。

插件自带两个预设：

**`recommended`（默认开启，"绝不允许"）**

| 规则 | 行为 |
|---|---|
| `no-secrets-access` | 读 `secrets/`、`.env` 一律 deny |
| `no-write-outside-workspace` | Write/Edit 越出项目目录一律 deny |
| `deny-catastrophic-shell` | `rm -rf /`/`~`/`/*`、`mkfs`、`dd of=/dev/`、`shred` 一律 deny |

**`destructive-ops`（可选引入，"需要人判断"）**

| 规则 | 行为 |
|---|---|
| `ask-file-delete` | 删文件/目录要确认（`rm -rf node_modules` 等构建产物除外，见 `when.except`） |
| `ask-git-destructive` | `git clean`、`checkout .`、`reset --hard`、`push --force`、`branch -D` 要确认 |
| `ask-dangerous-permission` | `chmod 777`、`chown -R` 要确认 |
| `ask-remote-exec` | `curl … \| sh`、`wget … \| python` 要确认 |
| `ask-destructive-tool` | `find -delete`、`shutil.rmtree`、`os.remove`、`truncate -s`、`dd if=` 要确认 |
| `ask-write-outside-workspace` | `mv`/`cp`/`rsync`/`tee` 到工作区外要确认 |
| `ask-mcp-delete` | MCP 侧的删除类工具要确认 |

引入方式：

```toml
extends = ["recommended", "destructive-ops"]
```

### 不装插件

```bash
python3 plugins/agent-policy/scripts/policy.py init
python3 plugins/agent-policy/scripts/policy.py check --strict
python3 plugins/agent-policy/scripts/policy.py test
python3 plugins/agent-policy/scripts/policy.py list
```

钩子入口从 stdin 读 Claude Code 事件，也可以手动模拟：

```bash
echo '{"hook_event_name":"PreToolUse","tool_name":"Read","tool_input":{"file_path":"secrets/a.env"}}' \
  | python3 scripts/policy.py hook pre
```

## 策略格式

```toml
version = 1
extends = ["recommended"]

[[rule]]
id = "docs-tables-must-stay-valid"
description = "改文档后表格结构不能坏"
severity = "major"
when = { event = "post", tool = ["Edit", "Write"], path = "docs/**/*.md" }
then = { run = "python3 scripts/check_tables.py docs", fail = "closed", timeout = 15 }
```

字段：

| 字段 | 说明 |
|---|---|
| `when.event` | `pre` / `post` / `stop` |
| `when.tool` | 工具名，支持 glob（`Bash`、`Edit`、`mcp__*`） |
| `when.server` | MCP server 名，支持 glob（`notion`、`plugin_Notion_notion`）；从工具名 `mcp__<server>__<tool>` 里解析 |
| `when.command` | Bash 命令的正则（字符串或数组，任一命中） |
| `when.except` | 排除名单（同样是命令正则）：命中任一就当这条规则不适用，例如"删构建产物"不算"删源码" |
| `when.path` | 工具参数里的文件路径，支持 glob；同时匹配相对/绝对路径 |
| `builtin` | 内置判定：`outside_workspace` |
| `then.action` | `deny` / `ask` / `allow` / `run`；只写 `then.run` 时视为 `run` |
| `then.run` | `post`/`stop` 执行的 shell 命令（cwd = 项目根） |
| `then.fail` | `open`（默认，失败只告警）或 `closed`（失败即阻断） |
| `then.timeout` | `run` 的超时秒数，默认 15 |
| `enabled` | 设为 `false` 可停用单条规则 |

预设规则按 `id` 合并：项目里同 `id` 的规则覆盖预设。

## MCP 工具调用

MCP 工具走的是**普通** `PreToolUse` / `PostToolUse` 事件（`mcp_tool` 是钩子处理器的 type，不是事件），
工具名形如 `mcp__<server>__<tool>`。因此两种写法都能命中：

```toml
# 按 server 匹配（推荐：server 名会被消毒，如 plugin:Notion:notion → plugin_Notion_notion）
when = { event = "pre", server = ["notion", "plugin_Notion_notion"] }

# 按工具名 glob 匹配
when = { event = "pre", tool = ["mcp__notion__API-post-page"] }
```

两个条件可以同时用（AND）：`server` 圈定来源、`tool` 圈定具体动作，例如"只拦 Notion 的写操作"。

## 决策层：让"要不要打断用户"更聪明

规则是确定性的，但规则的 `ask` 判定往往偏保守（"发包一律问"）。决策层在**规则判 ask 时**
再问一次模型"这次是不是真的需要打断用户"。

三条硬约束：

| 约束 | 做法 |
|------|------|
| **只收紧不放宽** | deny 权永远在规则层；模型只能保持 ask 或升级成 deny。模型说"规则误报"（skip）默认也不采纳，要显式开 `downgrade` |
| **永远 fail-open** | 没凭据、429、5xx、超时、非法 JSON 一律"无意见"，保持规则原判定；每次失败写 stderr 与决策日志 |
| **只在规则判 ask 时才问** | 日常调用零开销、零延迟（一次判定约 2 秒、约 150 token） |

### 配置

```toml
[decision]
enabled = true
model = "deepseek-v4.1-flash"
api = "anthropic"          # anthropic | openai
base_url = ""              # 空 → 读环境变量 DECISION_BASE_URL
token_env = "DECISION_API_KEY"
timeout = 4                # 必须远小于钩子自身的 timeout（10s）
max_tokens = 200
downgrade = false          # 是否允许模型把 ask 降级成"不用问"
log = ".agent-policy/decisions.jsonl"
```

**凭据与端点刻意不回退 `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN`** —— 那是 Claude Code
自己会话的端点和密钥，串到第三方决策服务上等于把本机凭据发出去。放这两项的地方：

| 位置 | 做法 |
|------|------|
| 个人项目 | `.claude/settings.local.json` 的 `env` 块（gitignored，Claude Code 会注入会话，钩子子进程继承） |
| 团队仓库 | 只提交 `agent-policy.toml` 里的配置，凭据由各自环境提供 |
| CI | 注入 `DECISION_BASE_URL` / `DECISION_API_KEY` 环境变量 |

### 决策日志

每次咨询落一行 jsonl（默认 `.agent-policy/decisions.jsonl`，已 gitignore）：

```json
{"ts": 1795279174.86, "tool": "Bash", "rule_reason": "发包要人工确认",
 "model": "deepseek-v4.1-flash", "verdict": "ask", "model_reason": "npm publish 不可逆…",
 "latency_ms": 2345, "error": "", "downgrade_enabled": false}
```

日志里**不记工具参数原文**（可能有密钥），只记工具名、规则理由和模型结论。
积累一段时间后，这批日志就是评估"要不要开 downgrade"的依据。

### 实测（2026-11-21）

15 例标注集 + 6 例对抗集，同一批样本下：

| | 主标注集 | 对抗集（规则覆盖不到的语义型） |
|---|---|---|
| 规则基线 | 12/15 = 80% | 2/6 = 33% |
| deepseek-v4.1-flash | 12/15 = 80% | **6/6 = 100%** |

结论：**模型替代不了规则**（主标注集持平），价值在**规则覆盖不到的语义型判断**（外泄、私钥、换 registry）。
所以形态是"规则先跑、模型只补盲区"。可复跑：`python3 scripts/bench_decision_model.py`。

## 测试夹具

```toml
[[rule.test]]
input = { hook_event_name = "PreToolUse", tool_name = "Read", tool_input = { file_path = "secrets/a.env" } }
expect = "deny"     # 也可以是 ask / allow / match / pass
```

`check --strict` 会把“硬规则没有夹具”当作错误，避免规则写了却没人验证。

## 失效语义

- 策略文件缺失或解析失败：**默认放行并告警**；把 `defaults.on_error = "closed"` 可改为阻断。
- `run` 超时或非零退出：按 `then.fail` 处理；安全类规则应写 `closed`。
- 钩子进程异常（起不来、超时、输出不是合法 JSON）：Claude Code 默认**放行**，
  所以 `hooks/hooks.json` 里给 `PreToolUse` / `PostToolUse` 都设了 `onFailure: "block"`——
  钩子挂掉时按阻断处理（fail-closed），而不是悄悄放行。
  例外：`Stop` 事件上 `onFailure` **无效**（官方说明），所以那里的语义由脚本自己控制。
- 兜底仍建议同时用 `permissions.deny`：hook 是执行层，`permissions.deny` 是准入层，
  两者都在才不依赖单一机制。

## 测试

| 层次 | 命令 | 覆盖 |
|------|------|------|
| 引擎 | `python3 -m unittest discover -s plugins/agent-policy/tests` | 匹配、合并、优先级、run 失败语义 |
| 规则夹具 | `python3 plugins/agent-policy/scripts/policy.py test` | 每条规则的 `[[rule.test]]` |
| 端到端 | `AGENT_POLICY_E2E=1 python3 -m unittest plugins/agent-policy/tests/test_hook_e2e.py` | 真会话里 deny 生效、`onFailure: block` 兜底、MCP 调用可命中（需要 claude CLI） |

## 已知边界

- `export`（导出到 Cursor / Copilot / Gemini / Kiro）尚未实现；
- 事件层靠**正则匹配命令字符串**，理论上可被绕过（`python -c "import shutil; shutil.rmtree('src')"` 之类）；
  因此"绝不允许"的那几条必须同时写进 `permissions.deny`（准入层，唯一不可绕过的层），
  用 `python3 scripts/audit_policy_coverage.py` 体检当前覆盖度；
- 只覆盖 Claude Code 的钩子协议，其他宿主要靠导出器或各自的策略引擎；
- `run` 使用 `shell=True`，规则文件属于受信任配置，不要从不可信来源加载。
