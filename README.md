<div align="center">

# Mini Claude Code

**迷你版 Claude Code** — 工具调用 + 主从多 Agent 并发，在一个 CLI 里跑完整开发循环。

[![Python](https://img.shields.io/badge/Python-3.10--3.12-blue)](https://www.python.org)
[![Tests](https://img.shields.io/badge/Tests-2354%20collected-brightgreen)](tests/)
[![Tools](https://img.shields.io/badge/Tools-17%20core%20%2F%2030%20total-orange)](#可用工具30个默认精炼暴露17个核心工具)
[![Models](https://img.shields.io/badge/Models-Claude%20%7C%20OpenAI%20%7C%20Gemini%20%7C%20DeepSeek%20%7C%20Ollama-green)](#特性)

</div>

## 特性

- **工具调用**：默认向主模型暴露 **17 个高信噪比核心编程工具**（总注册 30 个，设 `EXPOSE_ALL_TOOLS=true` 可展开全量），涵盖文件读写编辑、递归代码检索、命令与后台任务、Web 抓取、持久记忆保存、计划审批、任务清单及子 Agent 探索/执行
- **主Agent + 子Agent隔离协作**：主Agent保持上下文精炼，可通过 `spawn_agent` 派发子Agent执行代码库探索调研或独立文件修改（默认等待并直接带回结论，`wait=false` 支持后台并发 + `get_result` 收集）
- **文件锁机制**：支持多Agent安全并行开发同一项目，自动检测冲突
- **多模型支持**：Claude / OpenAI / Gemini / DeepSeek / Ollama 及任意本地 OpenAI 兼容端点（如 `llama-server`）
- **混合CLI模式**：REPL交互 + 命令行参数（`--workspace` / `--model` 在 `repl`、`ask`、`ask --full` 统一生效）
- **分层命令安全 + 权限联动**：硬安全红线（高危破坏、`.env`/`.ssh` 等敏感路径、`python -c`/`node -e`/`find -exec`/禁用模块）在任何模式下均硬拒；Windows/Unix 常用研发命令及安全组合命令（`&&`/`||`/`|`）直接放行；`pip install`、`git push`、重定向等非常规命令自动接入 `PermissionManager` 确认通道（回 `yes` 会话放行）
- **会话持久化与用户画像**：SQLite checkpoint + 启动时恢复提示，`/save`、`/load`、`/resume` 与 `/reset` 完整同步底层 checkpoint 线程；`/profile` 用户画像（语言、工作流、自定义偏好提示词、默认模型）实时生效并注入系统上下文
- **工具降级**：连续失败 3 次自动跳过工具，10 分钟后自动恢复
- **Skills 系统**：从 `~/.mini-claude/skills/` 加载 SKILL.md，支持 `/skill` 调用和自动匹配
- **任务清单**：`todo_write` 维护会话 todo；Task v2（`task_create/update/list/get`）支持多任务、依赖边（防环）与委派——主代理 `task_update(owner=<agent_id>)` 指派、子代理认领推进（对齐 Claude Code Task 系统）；清单**跨会话落盘**（`<工作区>/.mini-claude/tasks.json`，重启新会话自动接续，resume 以 checkpoint 为准）
- **双通道持久记忆**：自动加载 `~/.mini-claude/CLAUDE.md`、工作区 `CLAUDE.md` 与 `CLAUDE.local.md` 作为持久约定（支持 `@path` 引用展开，5 跳防环，`CLAUDE_MD_ENABLED` 可关）；除用户手动 `# <内容>` / `/memory add` 外，模型可通过 `memory_save` 工具主动跨会话沉淀项目规范与避坑经验（含密钥拦截与幂等去重）
- **MCP 支持**：接入 Model Context Protocol 服务器（stdio + streamable HTTP），远端工具以 `mcp__<server>__<tool>` 动态注册，默认走确认通道；http server 支持 OAuth 2.0 授权码 + PKCE（401 自动触发、token 落盘自动刷新）；resources/prompts 经 `mcp_list_resources`/`mcp_read_resource`/`mcp_list_prompts`/`mcp_get_prompt` 只读访问（对齐 Claude Code 生态）
- **Hooks**：PreToolUse/PostToolUse/Stop/UserPromptSubmit/Notification/SubagentStop/SessionStart/SessionEnd/PreCompact/SubagentStart 十事件（对齐 Claude Code 事件面），用户自配 shell 命令（stdin JSON / exit 2 阻断 / replacement 替换 / additionalContext 注入），超时强杀
- **细粒度权限**：default/accept_edits/plan/bypass 四模式（shift+tab 循环）+ allow/ask/deny 规则——支持 Claude Code 的 `Tool(specifier)` 语法：`run_command(git diff:*)` 命令前缀、`edit_file(src/**)` 路径 glob、`web_fetch(domain:x)` 域名（与遗留 `tool:pattern` 并存），deny > ask > allow > 模式默认；plan 模式配 `exit_plan_mode` 审批流（批准即转执行）
- **会话回退**：`/rewind` 列出回合边界 checkpoint，支持 `[chat|code|both]` 三种范围——对话分叉重跑之外还能**恢复文件**（write/edit/force_write 的修改按快照时间戳回放：改写恢复、新建删除；会话内日志，侧门修改除外）
- **上下文压缩**：`/compact [指令]` 手动压缩会话历史（LLM 摘要 + 新线程播种，旧 checkpoint 链保留；自定义指令透传摘要提示词）；**auto-compact** 回合前预算超限自动压缩落盘（`AUTO_COMPACT_ENABLED` 可关，60s 冷却）
- **多工作目录**：`/add-dir <目录>` 会话级追加工作根（路径校验对所有已注册根放行，保护路径与穿越检查不放松）
- **后台任务**：`run_background` 输出落盘，`task_output`/`task_kill` 读取与终止（对齐 BashOutput/KillShell）
- **模型热切换**：`/model <name>` 会话内即时切换（含子代理），`.env` 默认值不动
- **测试规模**：2354 个测试用例（实测 `--collect-only` 收集数）

## 安装

```bash
# 基础安装（CLI + 主 Agent 循环）
pip install -e .

# 推荐：一次装全（测试/搜索/向量/追踪/健康服务）
pip install -e ".[dev,web,vector,tracing,server]"

# 开发/改代码：带依赖锁合面，与 CI 的解析结果完全一致（constraints.txt 说明见文件头）
pip install -e ".[dev]" -c constraints.txt
```

缺件时命令会给中文指引而非 traceback：
`web_search` 需 `[web]`，`trace --enable` 需 `[tracing]`，
`serve-health` 需 `[server]`，向量记忆需 `[vector]`。

## 使用

### REPL模式

```bash
mini-claude
```

进入交互式环境，支持多轮对话和工具调用。

### 命令模式

```bash
# 简单问答
mini-claude ask "你好，介绍一下你自己"

# 文件操作
mini-claude ask "读取README.md文件"
mini-claude ask "列出src目录下的所有Python文件"

# Web搜索
mini-claude ask "搜索Python异步编程最佳实践"

# 代码分析
mini-claude ask "分析当前项目的代码结构"

# 完整主循环（多步工具/错误恢复，慢但能多轮）
mini-claude ask --full "并行创建三个 API 模块并自验"
```

| 模式 | 循环 | 单次内多轮 | 跨会话恢复 | 花费 | 用途 |
|------|------|-----------|-----------|------|------|
| `ask`（默认） | 快捷两步 | 否 | 否 | 便宜 | 问答、单批工具 |
| `ask --full` | 完整主图 | 是 | 否（无 checkpoint） | 贵 | 单条命令多步活 |
| REPL | 完整主图+会话 | 是 | 是 | 贵 | 日常干活 |

### 查看状态

```bash
mini-claude status
```

## 多Agent并行开发

mini-claude 支持多个 Agent 安全地并行开发同一个项目：

### 架构：主从模式

```
┌─────────────────────────────────────────────────────┐
│                    主 Agent                          │
│  (接收用户请求，规划任务，启动子Agent，汇总结果)      │
└─────────────────┬───────────────────────────────────┘
                  │ plan_parallel → execute_parallel
        ┌─────────┼─────────┬─────────┐
        ▼         ▼         ▼         ▼
   ┌─────────┐ ┌─────────┐ ┌─────────┐ ┌─────────┐
   │子Agent 1│ │子Agent 2│ │子Agent 3│ │子Agent N│
   │(独立执行)│ │(独立执行)│ │(独立执行)│ │(独立执行)│
   └─────────┘ └─────────┘ └─────────┘ └─────────┘
```

### 智能并行执行

使用 `plan_parallel` 和 `execute_parallel` 实现智能并行：

```
> 并行开发三个API模块：
1. 创建 src/api/user.py - 用户API
2. 创建 src/api/product.py - 产品API
3. 创建 src/api/order.py - 订单API
```

LLM 会自动调用：
1. `plan_parallel` - 分析依赖关系，检测文件冲突
2. `execute_parallel` - 按依赖层级并行执行
3. `aggregate_results` - 自动汇总所有结果

### 依赖管理

支持任务依赖声明：

```json
{
  "id": "task_1",
  "description": "创建数据库模型",
  "target_files": ["models.py"]
},
{
  "id": "task_2",
  "description": "创建API路由",
  "target_files": ["routes.py"],
  "depends_on": ["task_1"]  // 等待 task_1 完成
}
```

### 文件锁机制

- **读锁**：多个 Agent 可同时读取同一文件
- **写锁**：写文件时获取独占锁，阻止其他 Agent 同时写入
- **冲突检测**：写入前检查文件是否被其他 Agent 修改过

### 冲突处理

当检测到冲突时，会提示：

```
Error: Conflict detected - File was modified by another agent.
Original hash: a1b2c3d4..., Current hash: e5f6g7h8...
Use 'force_write' to overwrite.
```

使用 `force_write` 工具可以强制覆盖（谨慎使用）。

### 并行工具一览

| 工具 | 功能 |
|------|------|
| `plan_parallel` | 规划并行任务，分析依赖，检测冲突 |
| `execute_parallel` | 执行并行任务，自动汇总结果 |
| `parallel_status` | 查看执行进度和状态 |
| `aggregate_results` | 汇总所有任务结果 |
| `list_locks` | 查看所有活跃的文件锁 |
| `force_write` | 强制写入文件（忽略冲突） |

## Hooks 与权限

**Hooks**（`~/.mini-claude/hooks.json` 或 `<工作区>/.mini-claude/hooks.json`）：

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "run_command|write_file",
       "hooks": [{"type": "command", "command": "check.bat", "timeout": 15}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "inject-context.sh"}]}
    ],
    "SubagentStop": [
      {"hooks": [{"type": "command", "command": "review-gate.sh"}]}
    ]
  }
}
```

- payload 走 stdin；`PreToolUse` exit 2 或输出 `{"decision":"block","reason":...}` 阻断执行，结构化裁决 `{"hookSpecificOutput":{"permissionDecision":"allow|deny|ask","updatedInput":{...}}}` 可免确认/**强制确认**/拒绝/**改写工具入参**，payload 含 session_id/permission_mode/cwd（子进程另有 `$CLAUDE_PROJECT_DIR`）；`PostToolUse` 输出 `{"replacement": "..."}` 替换结果，`Stop` 在回合结束时触发；`UserPromptSubmit`（stdin 含 `prompt`）exit 2 / decision=block 拦截本轮输入，exit 0 的 stdout 或 `hookSpecificOutput.additionalContext` 注入本回合 system 上下文（不进持久化历史）；`Notification` 在工具请求确认时触发（stdin 含 `message`）；`SubagentStop`（stdin 含 `agent_id/agent_task/result_summary`）exit 2 / decision=block 让子代理带着原因继续（受迭代上限兜底）
- 尾部四事件均非阻断：`SessionStart`（stdin 含 `source: startup/resume`）stdout/`additionalContext` 注入**会话级**上下文（此后每回合都前置）；`SessionEnd`（stdin 含 `reason`）在 REPL 退出收口前触发；`PreCompact`（stdin 含 `trigger: manual/auto`）在 `/compact` 与自动摘要压缩前触发；`SubagentStart`（stdin 含 `agent_id/agent_task`）在子代理派生时触发
- 超时强杀；hook 失败不阻断主链路；子代理不触发

**权限**（`~/.mini-claude/settings.json` 或 `<工作区>/.mini-claude/settings.json`）：

```json
{"permissions": {"allow": ["run_command:git *"], "deny": ["run_command:rm *"], "ask": ["write_file:*"]}}
```

- 四模式 shift+tab 循环或 `/permissions <mode>`：default / accept_edits / plan（只读）/ bypass
- 裁决顺序 deny > ask > allow > 模式默认；ask 走确认通道（回复 yes 会话内放行）
- `/permissions` 查看状态，`/hooks` 查看已配 hook

## MCP 支持

REPL 启动时自动连接 `mcp.json` 里配置的 server（stdio 或 streamable HTTP），远端工具以 `mcp__<server>__<tool>` 注册进工具系统，LLM 可直接调用。

```bash
pip install -e ".[mcp]"        # 先装 SDK（pin 1.x）
```

配置文件（`~/.mini-claude/mcp.json` 或 `<工作区>/.mini-claude/mcp.json`，后者覆盖前者同名项，形态对齐 Claude Code）：

```json
{
  "mcpServers": {
    "fs": { "command": "uvx", "args": ["mcp-server-fs"], "trusted": false },
    "remote": { "type": "http", "url": "https://mcp.example.com/mcp", "headers": {"Authorization": "Bearer ..."} },
    "oauthed": { "type": "http", "url": "https://mcp.example.com/mcp", "auth": "oauth" }
  }
}
```

- **transport**：`type` 缺省时按字段推断（有 `command` → stdio 向后兼容、有 `url` → streamable HTTP）；`headers` 透传（放鉴权头）；`sse` 等其他类型 v1 显式拒绝并提示
- **OAuth（http server）**：`"auth": "oauth"`（或 `{"mode": "oauth", "scope": "mcp:read", "callback": "local|paste", "client_name": "..."}`）。连接遇 401 自动走 OAuth 2.0 授权码 + PKCE + 动态客户端注册（RFC 7591）+ 受保护资源发现（RFC 9728）：打印授权 URL → 浏览器回跳由本地回环回调 server 接住（`callback: "local"`，等待超时自动转手动粘贴）；`callback: "paste"` 用 OOB redirect_uri 全程手动粘贴完整回跳 URL——SSH/无浏览器环境的兜底路径。token 落盘 `~/.mini-claude/mcp-auth/<server>.json`（POSIX 0600），过期自动刷新，`/mcp` 状态可见授权与 token 摘要；授权失败/拒绝不阻断其他 server。连接真实服务的逐步手测指南见 [docs/mcp-oauth-guide.md](docs/mcp-oauth-guide.md)
- **resources/prompts**：server 连接后可用 `mcp_list_resources` / `mcp_read_resource`（server + uri）与 `mcp_list_prompts` / `mcp_get_prompt`（server + name + arguments）只读访问；prompt 可直接作斜杠命令键入——`/mcp__<server>__<prompt> [{json 参数}]` 展开注入输入流（对齐 Claude Code），均不走确认通道
- **确认通道**：未放行的 MCP 工具调用会暂停等待用户回复 `yes`（会话内放行）；`"trusted": true` 的 server 自动放行
- **REPL 命令**：`/mcp` 看状态（含 transport、endpoint 与 OAuth/token 摘要），`/mcp connect <name>` / `disconnect <name>` / `reload` 手动管理
- 子代理默认不可见 MCP 工具；`MCP_ENABLED=false` 可整体关闭

## 配置

复制 `.env.example` 为 `.env`，配置API密钥：

```env
# DeepSeek (默认)
OPENAI_API_KEY=your-deepseek-key
OPENAI_BASE_URL=https://api.deepseek.com

# 或使用其他模型
ANTHROPIC_API_KEY=your-claude-key
GOOGLE_API_KEY=your-gemini-key
```

## 可用工具（30个，默认精炼暴露17个核心工具）

> 主 Agent 默认仅暴露 17 个核心编程工具（`CORE_LLM_TOOLS` + 动态连接的 `mcp_*` 工具；存在活跃 Task v2 清单时自动附加 `task_*`）以降低 Schema Token 开销与小模型误选率；设 `EXPOSE_ALL_TOOLS=true` 可暴露全部 30 个工具。

### 文件操作与代码检索 (8个)
| 工具 | 功能 |
|------|------|
| `read_file` | 读取文件内容（支持行区间） |
| `write_file` | 写入文件（支持空文件创建、原子写与冲突检测） |
| `edit_file` | 精确替换编辑文件（默认要求 `old_text` 唯一匹配防误改，`replace_all=true` 批量替换；自动兼容并保持 `CRLF`/`LF` 行尾） |
| `force_write` | 强制写入文件（忽略锁冲突，按需开启） |
| `list_dir` | 列出目录内容 |
| `search_files` | 默认递归按 glob 搜索文件（异步线程执行，自动跳过 `.git`/`node_modules`/`.venv`/`__pycache__`） |
| `search_content` | 默认递归按文本或正则（`regex=true`）搜索代码内容（自动跳过噪音目录与二进制文件，超长单行按命中点截取上下文） |
| `list_locks` | 查看文件锁状态（按需开启） |

### 命令执行 (4个)
| 工具 | 功能 |
|------|------|
| `run_command` | 执行Shell命令（默认在 `workspace_root` 起跑，`cd` 工作目录与显式 `export`/`set` 环境变量跨调用持久，精确保留真实退出码） |
| `run_background` | 后台执行长时间命令（输出重定向落盘防管道阻塞） |
| `task_output` | 读取后台任务输出（对齐 BashOutput） |
| `task_kill` | 终止后台任务（对齐 KillShell） |

### Web (3个)
| 工具 | 功能 |
|------|------|
| `web_search` | Web搜索 |
| `web_fetch` | 抓取网页正文（含 SSRF 防护） |
| `weather` | 天气查询 |

### 持久记忆与计划模式 (2个)
| 工具 | 功能 |
|------|------|
| `memory_save` | 跨会话保存项目约定、避坑经验或用户偏好到 `CLAUDE.local.md` / `CLAUDE.md` / `~/.mini-claude/CLAUDE.md`（内置敏感凭据拦截与重复项跳过） |
| `exit_plan_mode` | 在只读 `plan` 模式下提交实施计划等待人工审批，批准后自动切换至 `accept_edits` 执行 |

### 任务清单 (5个)
| 工具 | 功能 |
|------|------|
| `todo_write` | 维护会话任务清单（全量提交，清单实时渲染给用户） |
| `task_create` | 创建任务（Task v2：编号、依赖边、可委派） |
| `task_update` | 更新任务状态/字段/依赖边/委派 owner（`deleted` 删除） |
| `task_list` | 列出全部任务（状态/owner/依赖） |
| `task_get` | 查看单个任务详情 |

### Agent协作 (8个)
| 工具 | 功能 |
|------|------|
| `spawn_agent` | 启动隔离上下文子Agent执行代码探索调研或定向修改（默认 `wait=true` 同步等待并直接返回结论；兼容 `general-purpose` 及 `.mini-claude/agents/*.md` 自定义类型） |
| `get_result` | 获取后台子Agent（`wait=false`）执行结果 |
| `spawn_parallel` | 并行启动多个子Agent（按需开启） |
| `list_agents` | 查看所有子Agent状态（按需开启） |
| `plan_parallel` | 规划并行任务（智能依赖拓扑模式，按需开启） |
| `execute_parallel` | 执行并行任务并自动汇总（按需开启） |
| `parallel_status` | 查看并行执行状态（按需开启） |
| `aggregate_results` | 汇总并行任务结果（按需开启） |

## 架构

```
CLI Layer (main.py, repl.py)
    ↓
Agent Loop (LangGraph: THINK → ACT → OBSERVE + 系统级异常恢复)
    ↓
LLM Layer (LiteLLM Provider)
    ↓
Tool & Gate Layer (PreToolUse Hook → PermissionManager → ToolRegistry)
    ↓
Lock & Persistence Layer (file_lock.py + AsyncSqliteSaver)
```

## 项目结构

```
mini-claude/
├── src/mini_claude/
│   ├── cli/          # CLI入口 + REPL + 模块化斜杠命令处理器
│   ├── agent/        # Agent核心（精简 LangGraph 状态机 + 子代理管理）
│   ├── tools/        # 工具层（30个注册工具，默认暴露17个核心工具）
│   ├── mcp/          # MCP客户端（stdio + streamable HTTP + OAuth 2.0）
│   ├── hooks/        # Hooks十事件调度与执行器
│   ├── permissions/  # 四模式 + Tool(specifier) 细粒度权限裁决
│   ├── skills/       # Skills系统（加载/注册/调用）
│   ├── llm/          # LLM抽象层 + 系统提示词与环境块装配
│   ├── config/       # Pydantic分层配置管理
│   ├── monitoring/   # 指标、健康检查与 OpenTelemetry 追踪
│   └── utils/        # 安全分级、文件历史回退、文件锁、CLAUDE.md 加载等
└── tests/            # 测试套件（2354 个用例）
```

## License

MIT
