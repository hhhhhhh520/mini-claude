# Mini Claude Code 项目规范

## 项目概述

基于 LangGraph 状态机与 LiteLLM 统一接口的多 Agent CLI 编程助手。

- **主循环**：`THINK → ACT → OBSERVE`（仅系统/LLM 故障进 `HANDLE_ERROR → RETRY`，普通工具报错经 `ToolMessage` 回流模型自纠）；同轮连续只读工具经 `asyncio.gather` 并发并保序回传
- **模型与工具**：支持 Claude / OpenAI / DeepSeek / Gemini / Ollama 及本地 OpenAI 兼容端点；内置 Prompt Caching、流式 Usage/Cost、Thinking 流与多模态图片；26 个注册工具（默认暴露 18 个核心工具 `CORE_LLM_TOOLS` 含 `repo_map` + 动态 `mcp_*`，`EXPOSE_ALL_TOOLS=true` 展开全量）
- **交互与治理**：`ToolRegistry.execute` 单点收口 Hooks（10 事件）+ 权限（四模式 + 命令三级安全）+ 工具降级；REPL 支持原地审批（`y`/`a`/`n [理由]`）、彩色 Diff、补全、`@file`/`!cmd`、`/diff` `/undo` `/rewind` `/init` `/cost` `/map`；CLI 支持 `-p`/`-c`/`-r`/stdin/`--output-format`
- **深入文档**：MCP OAuth 接入见 `docs/mcp-oauth-guide.md`，安装与命令速查见 `README.md`

## 安全约束

### 命令分级安全（`classify_command_safety` + `PermissionManager`）

- **硬安全红线（`blocked`，含 `bypass` 亦硬拒）**：
  - `python -c` / `python3 -c`、`node -e`/`--eval`/`-p`/`--print`、`find -exec`/`-execdir`/`-ok`
  - `python -m` 禁用模块黑名单：`subprocess`/`os`/`sys`/`ctypes`/`runpy`/`http.server`/`webbrowser`/`telnetlib`/`ftplib`（匹配模块及其父包；`-m <合法模块>` 后参数归目标模块不误拦）
  - `python <带目录成分的.py>` 相对路径按会话 `cwd`/`workspace_root` 解析校验越界即硬拒（纯文件名放行）
  - `DANGEROUS_PATTERNS`、命令替换/混淆注入（反引号、`$(...)`、`\xNN`）、`rm` 系统禁区、Shell 注入元字符（引号感知）
- **确认级（`confirm`，`default`/`accept_edits` 抛 `PermissionAskRequired`）**：`pip install/uninstall/-r/-e`、`git push`、`git reset --hard`、白名单外非常规命令及文件重定向（`>`/`>>`/`<`）
- **契约保持**：`validate_command()` / `validate_command_v2()` 保持严格白名单布尔语义；`run_command` / `run_background` 默认在 `settings.workspace_root` 起跑，Windows 下经独立临时 `.rc`/`.cwd` 文件捕获真实退出码
- **超时、解码与取消收口**：`run_command` 默认超时 120s（上限 600s），`asyncio.CancelledError` 时必杀子进程并清理临时 `.rc`/`.cwd`；`task_output` 支持 `wait_seconds`（0–60s）阻塞等待完成避免空轮询；`decode_subprocess_output`（严格 UTF-8 优先、失败回退 `gb18030`/`gbk`/系统编码，`_decode_windows_path_bytes` 优先命中真实目录）统一覆写 `run_command`/`task_output`/`!shell`/Windows `cwd_file` 防 GBK 中文乱码

### 敏感路径守卫

- `SENSITIVE_PATH_PATTERNS`（`safety.py`，白名单之前生效）：命令文本或 `@file`（`cli/completer.py` `_is_sensitive_mention_path`）命中 `.env`（`example/sample/template/dist` 放行）、`.ssh`、`id_rsa`/`id_ed25519`、`mcp-auth`、`*.pem`、`credentials` 一律拦截
- **已知边界（刻意接受）**：路径沙箱只约束文件工具；命令通道对非敏感沙箱外文件仍可读（对标权限制而非 OS 硬沙箱），勿擅自收紧

### 文件操作与检索

- **原子写与回退日志**：写入统一 temp+rename 原子操作；`/rewind` 与 `/undo` 依赖 `utils/file_history.py`（仅记录走 `_atomic_write` 的 `write_file`/`edit_file`/`force_write`，同路径只记最早一次、回放即消费，`record_before_write` 必在写前且失败静默）；`restore_since`/`undo_last` 恢复后必须失效 `ToolCache`
- **Stale File Guard 与即时诊断**：`utils/file_tracker.py` 记录 `read_file` 快照 `(mtime_ns, size, sha256)`，写/改前检测到外部修改拒绝盲盖；`utils/diagnostics.py` 对 `.py`（先 `lstrip("\ufeff")` 兼容 UTF-8 BOM）/ `.json` / `.toml` 附即时 `[Diagnostics]`；`/reset` 与测试 `autouse` fixture 须重置 `file_tracker` 与 `cost_tracker`
- **`ToolCache` 路径与失效红线**：`ToolCache._extract_file_path` 须按 `settings.workspace_root` 解析相对路径再校验 `mtime`；`ToolRegistry.execute` 在写类工具（`write_file`/`edit_file`/`force_write`/`run_command`/`memory_save`）后必须失效读缓存
- **编辑与读取**：`edit_file` 用 `check_file_write`（非 read），默认要求 `old_text` 唯一匹配（`replace_all=True` 批量），保持 `CRLF`/`LF`；`write_file` 允许空串；`ReadFileTool` 超大文件统一走 `clip_tool_result(..., spill_to_file=True)`（24k 阈值保头尾+落盘，动态预留注记长度保证 `<= max_chars` 幂等）
- **检索与多根**：`search_files` / `search_content` 在 `asyncio.to_thread` 递归剪枝 `DEFAULT_IGNORED_DIRS`（禁止回退主线程同步无剪枝 `glob`）；`search_content` 同时支持目录与单文件路径；`/add-dir` 额外根在 `safety._additional_roots`，`_within_roots` 必须带 `os.sep` 守卫且不放松 `PROTECTED_PATHS`/穿越/symlink 检查（Windows 用 `pathlib.resolve()` 处理 8.3 短名）
- **`web_fetch` SSRF 防护**：禁 localhost/私有 IP/link-local/`file://`，`socket.getaddrinfo()` 预解析防 DNS 重绑定，手动重定向 ≤ 5 跳逐跳校验

### 子代理隔离

- 白名单唯一事实源：`SUBAGENT_ALLOWED_TOOLS`（`SpawnAgentTool.ALLOWED_TOOLS`），禁止加入 `run_command`/`spawn_agent`/`spawn_parallel`/`mcp__*`
- 子代理模式经 `contextvars` 协程隔离；必须使用 `build_agent_graph_no_checkpoint()`；默认 `wait=True` 同步返回，写失败不得提前收工，只读文本收工同样触发 `SubagentStop` hook

### Hooks、权限与原地审批

- `ToolRegistry.execute` 裁决顺序固定：**PreToolUse hook → 权限门 → 执行**（子代理跳过双门）。PreToolUse 支持 `deny` / `permissionDecision=allow|ask|deny` / `updatedInput`（多值时 `deny > ask > allow`）；权限门裁决顺序 `deny > ask > allow > 模式默认`
- 十事件面：`PreToolUse`/`PostToolUse`/`Stop`/`UserPromptSubmit`/`Notification`/`SubagentStop`/`SessionStart`/`SessionEnd`/`PreCompact`/`SubagentStart`；hook 失败/超时强杀不阻断主链路（`UserPromptSubmit`/`SubagentStop` exit 2 除外）；`AgentState.hook_context` 为全量替换语义，`create_turn_increment` 每轮必传（空串清空上轮）
- 确认前缀路由统一收敛在 `utils/confirmations.py`；REPL 经 `cli/approval.py` `ContextVar`（默认 `None`）启用原地审批，`allow_once` 必走 `temporary_approval_scope` 在 `finally` 撤权，`deny` 回 `ToolMessage(status="error")`；未设回调时严格保持既有 `WAITING_CONFIRMATION`/报错路径

### MCP 约束

- SDK 严格 pin `mcp>=1.30.0,<2.0.0`；未设 `trusted: true` 的 server 默认走会话内存确认（不持久化放行）
- `_open_connection` 必须吞次生取消异常、经 `_extract_connect_failure` 还原原始错包成 `McpConnectError`/`McpOAuthError`，禁止裸放 `CancelledError`；`aclose` 仅在同一任务内直接 `await`
- `mcp/token_store.py` 与 `mcp/oauth.py` 顶层不得 `import mcp`（CI 无 SDK 环境须可收集）

### LLM、配置与系统提示层级

- **配置加载优先级（`cli/main.py` `load_environment`）**：进程环境变量 > `Path.cwd() / ".env"` > `~/.mini-claude/.env`，加载后同步回 `settings` 单例（含 `WORKSPACE_ROOT`、`THINKING_LEVEL`）；禁止调用无参 `load_dotenv()`（其默认 `usecwd=False` 会沿源码安装路径错加载仓库 `.env`）
- **思考深度控制（`/think <off|low|high|auto>`）**：`settings.thinking_level` 默认 `auto`（不传额外参数）；`llm/provider.py` `build_thinking_kwargs` 对自定义 OpenAI 兼容网关/本地推理（如 `llama-server` Spark-X2.6）透传 `extra_body={"chat_template_kwargs": ...}`，遇不支持参数时自动剥离回退一次（不误重试 `MODEL_DISABLED`/`model_not_found`）
- **系统消息装配**：`build_system_messages` 归属 `llm/prompts.py`（含 `<env>` 与 `<git_context>`），`cli`/`ask` 层不得从 `agent.nodes._shared` 导入；静态 `skills` 必置于易变 `hook_context` 之前保障前缀缓存；`apply_prompt_caching` 禁止原地修改入参；流式 `stream_options={"include_usage": True}` 保留无参回退；`act.py` 传 `reasoning_callback` 前用 `inspect.signature` 兼容测试桩
- **懒加载单例**：禁止 import 期 `from ._shared import llm_provider`，必须经 `get_llm_provider()` 取用；测试注入走 `cli.main._build_ask_llm` 或属性 patch `_shared.llm_provider`
- **错误展示与重试**：`act.py` 对 `400`/`401`/`402`/`403`/`404`/`MODEL_DISABLED`/`model_not_found`/`invalid_request_error` 直接判不可重试（`retry_count=3`）；非 `DEBUG` 日志级别禁止 `exc_info=True` 刷终端堆栈；`ask` 模式下三类确认异常经 `_execute_ask_tool` 转可读工具错误回流

### Checkpoint、会话与 CLI 约束

- `graph.py` 使用 `AsyncSqliteSaver`（禁改回 `MemorySaver`），仅能在运行中事件循环内调 `build_agent_graph()`；`JsonPlusSerializer` 显式注册 `allowed_msgpack_modules=[("mini_claude.agent.state", "StopReason")]`（CI 开启 `LANGGRAPH_STRICT_MSGPACK=true`，新增状态自定义类型须同步注册），并对 `langgraph-checkpoint 3.x` 保留 `TypeError` 回退
- 所有退出路径（`repl`/`ask`）的 `finally` 必须收口：后台进程、checkpoint 连接（`close_checkpoint_connections`）、MCP 连接（`close_mcp_connections`）与共享 httpx client（`tools/_http.py`，禁止每次新建 `AsyncClient` 冻结事件循环）
- `ToolRegistry.execute()` 保留 `ToolDegradation` 降级检查（连续失败 3 次跳过、10 分钟重置）
- `--json` / `--output-format stream-json` 下置 `display._quiet = True` 静默视觉输出保证 stdout 纯净；`_MiniClaudeGroup` 支持 `-p [options...] "prompt"` 任意参数顺序；`_read_piped_stdin(has_prompt=True)` 须非阻塞探测管道（Windows `PeekNamedPipe` / POSIX `select`）；`run_full()` 耗尽 `--max-turns` 落在 `ToolMessage` 时向前取最近助手文本不泄漏裸工具日志
- `AgentDisplay` 经 `_ensure_windows_utf8_stdio` 单次 `reconfigure` 设 UTF-8（禁多次 `TextIOWrapper` 致 GC 关 stdout）；`main()` `ctx.obj` 参数须在所有子命令入口生效；流式输出比对 `display._last_streamed_text` 防重复渲染
- **默认工作区回退、Esc 急停与恢复回显**：`_resolve_cli_workspace` 在未传 `-w`、未设 `WORKSPACE_ROOT` 且默认 `./workspace` 不存在时自动回退 `os.getcwd()`（不改动 `Settings()` 默认契约）；`cli/interrupt.py` 在真实 TTY 的 `turn_task` 期间非阻塞监听独立 `Esc`（Windows `msvcrt` 跳过扫描码与 VT 方向键序列 / POSIX `cbreak` 必还原 `termios`），并在 `approval.py` 原地审批输入期间通过 `pause_escape_monitor()` 暂停避免抢键；REPL 恢复会话后经 `_sync_and_report_resumed_session` 读 checkpoint 并回显实际恢复消息条数

## LangGraph 与上下文治理约束

- `AgentState.messages` 为累加 `add` reducer：节点**只能返回增量**；缩减/替换持久化历史只能切换并播种新 `thread_id`（`/compact`/`/reset`/`/load`，旧线程保留且作废 `_rewind_configurable`，持久化前必跑 `_drop_orphan_tool_results`）
- **Task v2**：`state.tasks` 为唯一事实源（全量替换），`act` 每轮派发前须覆盖模块级 store，变更经 `state_extras["tasks"]` 写回；`task_*` 工具在 `execute_single_tool` 特化处理
- **工具协议 1:1 配对**：结果一律 `ToolMessage(role=tool + tool_call_id + status)`，禁止 `HumanMessage` 文本且不剥 `assistant.tool_calls`；批量中途挂起必须为剩余 `tool_call_id` 补齐占位 `ToolMessage`；确认挂起标 `status="success"`；`todo_write` 全部 `completed` 时允许 0 个 `in_progress`
- **两阶段上下文压缩**：`handle_token_budget` 先跑零成本 `utils/micro_compact.py` 再进摘要/截断；`TokenCounter._split_head_and_tail` 与 `_act_helpers._keep_recent_langchain_messages` 仅把真正的 `system`/已有摘要划入 `head`（严禁在 `act_node` 未前置 `system` 时把第 1 轮普通 `user` 钉在最前），硬保护当前活跃回合最后一条 `user` 与 `tool_calls`/`tool` 配对，超预算优先压薄 `role=tool` 正文绝不砍当前指令；系统提示与 skills 不进 `state["messages"]`
- **记忆注入**：`CLAUDE.md` 链（用户 → 项目 → `CLAUDE.local.md`）`@path` 展开须保持全局共享字符预算递减与缺失原文保留；`memory_save` 属 `EDIT_TOOLS` 并经敏感输入拦截与幂等去重；`UserProfile` 仅在磁盘文件存在时注入 `<user_profile>`
- **错误检测**：`observe._is_tool_error_message` 只认结构化标记，禁止自然语言关键词匹配

## 依赖与 CI 约束

- 装包带锁合面：`pip install -e ".[dev]" -c constraints.txt`
- `tests/test_integration` 在 CI 下以不可达 `OPENAI_BASE_URL` 运行，必须全 mock 不可打真网
- `config/settings` 只允许 `settings/` 目录包，禁止再造同名 `.py` shim
- **架构精简守卫**：禁止重新引入未接入的 DI 包装层（`context/`）、旧多节点图（`plan`/`reflect`/`check_completion`）、向量记忆/Prometheus/OTel/SMTP 告警/HTTP 探针服务与旧版并行拓扑工具（`plan_parallel`/`execute_parallel`）；CI 回归任务直接执行离线 `pytest`

## 问题修复与测试纪律

- 发现 Error/Exception/Traceback 必须先追根因再修，严禁表面修补；核心/节点/图改动必跑 `tests/test_integration/test_graph_checkpoint.py` 及相关单测；重要根因归档在 `issues/` 目录
