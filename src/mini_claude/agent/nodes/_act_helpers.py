"""Helper functions for act_node."""

import asyncio
import json
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from ._shared import (
    get_token_counter,
    TokenLimitStrategy,
    PathConfirmationRequired,
    settings,
    logger,
    get_llm_provider,
)
from ...mcp.bridge import McpConfirmationRequired
from ...permissions.manager import PermissionAskRequired, PlanApprovalRequired
from ...utils.result_clip import clip_tool_result


def convert_message(msg) -> Dict[str, Any]:
    """Convert LangChain message to LiteLLM wire format.

    ISSUE-026：线格式必须符合 OpenAI 函数调用协议——assistant 历史携带
    tool_calls、工具结果为 role=tool + tool_call_id。Qwen 类网关按消息形状
    判定函数调用模式，形状偏离（剥 tool_calls / 结果走 user 文本）会让模型
    从第二轮起退化为原生 <tool_call> 文本输出，工具不再执行。

    Args:
        msg: LangChain message (HumanMessage, AIMessage, SystemMessage, ToolMessage)

    Returns:
        Dict in LiteLLM/OpenAI wire format
    """
    if isinstance(msg, ToolMessage):
        d: Dict[str, Any] = {
            "role": "tool",
            "tool_call_id": msg.tool_call_id,
            "content": msg.content,
        }
        if getattr(msg, "name", None):
            d["name"] = msg.name
        return d
    if isinstance(msg, AIMessage):
        d = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            d["tool_calls"] = [
                {
                    "id": tc["id"],
                    "type": "function",
                    "function": {
                        "name": tc["name"],
                        "arguments": json.dumps(tc.get("args", {}), ensure_ascii=False),
                    },
                }
                for tc in msg.tool_calls
            ]
        return d
    if isinstance(msg, HumanMessage):
        return {"role": "user", "content": msg.content}
    if isinstance(msg, SystemMessage):
        return {"role": "system", "content": msg.content}
    return {"role": "user", "content": str(msg.content)}


async def handle_token_budget(
    messages: List,
    litellm_messages: List[Dict],
    token_counter,
    thread_id: str = "",
) -> Tuple[List, List[Dict]]:
    """Handle token budget check and apply strategy if needed.

    Args:
        messages: LangChain messages
        litellm_messages: LiteLLM format messages
        token_counter: TokenCounter instance
        thread_id: 会话线程 ID（PreCompact hook 的 payload 字段）

    Returns:
        Tuple of (updated_messages, updated_litellm_messages)
    """
    budget_check = token_counter.check_budget(
        litellm_messages,
        reserved_output=settings.token_reserved_output,
    )

    # Determine if we need to compress (either over budget OR warning)
    need_compress = not budget_check["ok"] or budget_check.get("action") == "warn"

    if need_compress:
        # Stage 1：零成本 Micro-Compact——先折叠早期超长工具输出，若已回落预算内则跳过昂贵摘要
        from ...utils.micro_compact import micro_compact_messages

        mc_litellm, saved_chars = micro_compact_messages(litellm_messages)
        if saved_chars > 0:
            litellm_messages = mc_litellm
            logger.info("act_node: micro-compact saved chars", saved_chars=saved_chars)
            budget_check = token_counter.check_budget(
                litellm_messages,
                reserved_output=settings.token_reserved_output,
            )
            need_compress = not budget_check["ok"] or budget_check.get("action") == "warn"

    if need_compress:
        stats = budget_check.get("stats", {})
        usage_percent = stats.get("usage_percent", 0)

        if token_counter.strategy == TokenLimitStrategy.SUMMARIZE:
            # Try LLM summarization first
            logger.debug(f"act_node: token at {usage_percent}%, attempting summarization")
            # PreCompact hook（auto）：自动摘要压缩前触发，只通知不判断。
            # 注意相对导入是三级（agent/nodes → hooks），两级会解析到不存在的
            # mini_claude.agent.hooks 且被下面的 try 吞掉。
            try:
                from ...hooks.dispatcher import get_hook_dispatcher

                await get_hook_dispatcher().dispatch_pre_compact(
                    trigger="auto", thread_id=thread_id
                )
            except Exception as hook_err:
                logger.debug("pre_compact hook failed", error=str(hook_err))
            try:

                async def llm_chat_for_summary(messages: List[Dict], **kwargs) -> Dict:
                    return await get_llm_provider().chat(messages=messages, **kwargs)

                summarized, summary_text = await token_counter.summarize_messages(
                    litellm_messages,
                    llm_chat_func=llm_chat_for_summary,
                )

                # Verify summarization actually reduced tokens
                new_stats = token_counter.get_usage_stats(summarized)
                new_usage_percent = new_stats.get("usage_percent", 0)
                if new_usage_percent < usage_percent:
                    litellm_messages = summarized
                    logger.info(
                        f"act_node: summarization reduced tokens from {usage_percent}% to {new_usage_percent}%"
                    )
                    # Sync LangChain messages
                    messages = _sync_messages_after_summary(messages, litellm_messages)
                else:
                    # Summarization didn't help, fallback to truncate
                    logger.warning(
                        "act_node: summarization didn't reduce tokens, falling back to truncate"
                    )
                    messages, litellm_messages = _truncate_messages(
                        messages, litellm_messages, token_counter
                    )

            except Exception as e:
                # Summarization failed, fallback to truncate immediately
                logger.warning(f"act_node: summarization failed ({e}), falling back to truncate")
                messages, litellm_messages = _truncate_messages(
                    messages, litellm_messages, token_counter
                )

        elif token_counter.strategy == TokenLimitStrategy.TRUNCATE:
            logger.debug(f"act_node: token at {usage_percent}%, truncating messages")
            messages, litellm_messages = _truncate_messages(
                messages, litellm_messages, token_counter
            )

        else:
            # Warn strategy - just log warning
            logger.warning(budget_check["reason"])

    return messages, litellm_messages


def _keep_recent_langchain_messages(messages: List, keep_last: int) -> List:
    """安全保留最近若干条 LangChain 消息：
    - 仅保留前置 SystemMessage（不把第 1 轮 HumanMessage 误当系统消息留下）；
    - 必须保留最近一条 HumanMessage（防止当前回合指令丢失）；
    - 不在带 tool_calls 的 AIMessage 与 ToolMessage 之间切断。
    """
    if not messages:
        return []
    sys_end = 0
    while sys_end < len(messages) and isinstance(messages[sys_end], SystemMessage):
        sys_end += 1
    sys_prefix = messages[:sys_end]
    rest = messages[sys_end:]
    if not rest:
        return sys_prefix

    tail_start = max(0, len(rest) - max(keep_last, 1))
    last_human_idx = None
    for idx in range(len(rest) - 1, -1, -1):
        if isinstance(rest[idx], HumanMessage):
            last_human_idx = idx
            break
    if last_human_idx is not None and tail_start > last_human_idx:
        tail_start = last_human_idx

    while tail_start > 0 and isinstance(rest[tail_start], ToolMessage):
        tail_start -= 1
    while tail_start < len(rest) and isinstance(rest[tail_start], ToolMessage):
        tail_start += 1

    return sys_prefix + rest[tail_start:]


def _sync_messages_after_summary(messages: List, litellm_messages: List[Dict]) -> List:
    """Sync LangChain messages with summarized LiteLLM messages."""
    if len(litellm_messages) < len(messages):
        summary_idx = None
        for i, msg in enumerate(litellm_messages):
            if msg.get("role") == "assistant" and "[历史对话摘要]" in msg.get("content", ""):
                summary_idx = i
                break

        if summary_idx is not None:
            sys_end = 0
            while sys_end < len(messages) and isinstance(messages[sys_end], SystemMessage):
                sys_end += 1
            new_messages = list(messages[:sys_end])
            new_messages.append(AIMessage(content=litellm_messages[summary_idx]["content"]))
            keep_last = len(litellm_messages) - summary_idx - 1
            tail = _keep_recent_langchain_messages(messages[sys_end:], keep_last)
            new_messages.extend(tail)
            return new_messages
        return _keep_recent_langchain_messages(messages, keep_last=4)
    return messages


def _truncate_messages(
    messages: List, litellm_messages: List[Dict], token_counter
) -> Tuple[List, List[Dict]]:
    """Truncate messages to fit within budget while preserving active user turn."""
    truncated = token_counter.truncate_messages(litellm_messages)

    non_sys_count = sum(1 for m in truncated if m.get("role") != "system")
    if len(truncated) < len(litellm_messages):
        messages = _keep_recent_langchain_messages(messages, keep_last=max(non_sys_count, 1))
    else:
        messages = _keep_recent_langchain_messages(messages, keep_last=4)

    return messages, truncated


def parse_tool_calls(raw_tool_calls) -> List[Dict]:
    """Parse raw tool calls from LLM response.

    Args:
        raw_tool_calls: Raw tool calls from LLM response

    Returns:
        List of parsed tool calls with 'id', 'name', 'args' keys
    """
    tool_calls = []
    if not raw_tool_calls:
        return tool_calls

    for tc in raw_tool_calls:
        args = tc.get("arguments", "{}") if isinstance(tc, dict) else tc.function.arguments
        args_str = args if isinstance(args, str) else "{}"
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except json.JSONDecodeError as e:
                # JSON 解析失败，记录错误并返回原始字符串让 LLM 修正
                logger.warning(
                    "Failed to parse tool arguments JSON", error=str(e), args_preview=args_str[:200]
                )
                args = {"_parse_error": f"JSON 解析失败: {str(e)}", "_raw_args": args_str[:500]}

        name = tc.get("name", "") if isinstance(tc, dict) else tc.function.name
        if not name:
            continue

        # id 必须非空：role=tool 结果靠 tool_call_id 与 assistant.tool_calls 配对
        # （部分网关不回 id，回退生成确定性 id，两条消息用同一个才协议完整）
        call_id = (tc.get("id", "") if isinstance(tc, dict) else tc.id) or ""
        tool_calls.append(
            {
                "id": call_id or f"call_{len(tool_calls)}_{name}",
                "name": name,
                "args": args,
            }
        )

    return tool_calls


async def execute_single_tool(
    tool_name: str,
    tool_args: Dict,
    degr_manager,
    metrics_collector,
    trace_tool_call,
    new_messages: List,
    tool_call_id: str = "",
    tasks: Optional[List[Dict]] = None,
    state_extras: Optional[Dict] = None,
) -> Tuple[List, Dict]:
    """Execute a single tool call.

    所有分支的结果一律回传 ``ToolMessage``（ISSUE-026）：role=tool +
    tool_call_id 是 OpenAI 函数调用协议的硬性形状，user 文本回传会让
    Qwen 类网关从第二轮起丢失函数调用状态。``status`` 表示"本次调用是否
    出错"——确认挂起不是执行错误（observe 错误检测依赖此区分）。

    Args:
        tool_name: Name of the tool to execute
        tool_args: Arguments for the tool
        degr_manager: DegradationManager instance
        metrics_collector: MetricsCollector instance
        trace_tool_call: Trace function for tool calls
        new_messages: List to append result messages to
        tool_call_id: 对应 assistant.tool_calls 的 id（协议配对用）
        tasks: 当前 state.tasks（Task v2 工具的变更基线；None 时视为空清单）
        state_extras: 调用方（_execute_tools）的状态增量收集器——task 工具的
            变更写进 ``state_extras["tasks"]``（全量替换语义，与 todo_write
            的 todos 同通道），不影响返回值契约（不触发早退）

    Returns:
        Tuple of (updated_new_messages, state_update or None if should continue)
    """
    from ...tools import execute_tool

    # Check if tool should be skipped (degradation)
    if degr_manager.tool.should_skip(tool_name):
        replacement = degr_manager.tool.get_replacement(tool_name)
        if replacement:
            logger.info(
                "Tool degraded, using replacement", from_tool=tool_name, to_tool=replacement
            )
            tool_name = replacement
        else:
            logger.warning("Tool skipped due to failures", tool=tool_name)
            new_messages.append(
                ToolMessage(
                    content=f"Tool {tool_name} 被跳过（之前多次失败）",
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            return new_messages, None

    # Task v2 工具（task_create/update/list/get）：变更基线来自 state.tasks
    # （调用方传入），产物走 state_extras 全量替换回 state——工具拿不到
    # state，这是既有架构的写入通道（todo_write 先例）。同时把基线同步给
    # 模块级 store（ask 模式的唯一视图；act 每轮覆盖，rewind 分叉安全）。
    if tool_name in ("task_create", "task_update", "task_list", "task_get"):
        from ...tools import tasks as tasks_mod

        baseline = list(tasks or [])
        tasks_mod.set_session_tasks(baseline)

        if tool_name == "task_create":
            result_tasks, out, err = tasks_mod.apply_task_create(baseline, tool_args)
        elif tool_name == "task_update":
            result_tasks, out, err = tasks_mod.apply_task_update(baseline, tool_args)
        elif tool_name == "task_list":
            result_tasks, out, err = baseline, tasks_mod.apply_task_list(baseline), None
        else:
            out, err = tasks_mod.apply_task_get(baseline, tool_args.get("task_id", ""))
            result_tasks = baseline

        if err:
            logger.warning("Task tool failed", tool=tool_name, error=err)
            new_messages.append(
                ToolMessage(
                    content=err,
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            metrics_collector.record_tool_call(tool_name, success=False)
            return new_messages, None

        if state_extras is not None and result_tasks is not baseline:
            state_extras["tasks"] = result_tasks
            tasks_mod.set_session_tasks(result_tasks)
            # 跨会话落盘（收敛批次②D）：任务变更写透，重启后新会话可接续
            tasks_mod.persist_tasks(result_tasks)
        new_messages.append(
            ToolMessage(
                content=str(out),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
        )
        metrics_collector.record_tool_call(tool_name, success=True)
        return new_messages, None

    # Validate required parameters
    if tool_name in ["write_file", "edit_file"]:
        # Check for parse error first
        if tool_args.get("_parse_error"):
            error_msg = f"Error: 工具参数解析失败 - {tool_args['_parse_error']}"
            logger.warning(error_msg)
            new_messages.append(
                ToolMessage(
                    content=error_msg,
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            return new_messages, None

        if not tool_args.get("path"):
            error_msg = f"Error: Tool {tool_name} requires 'path' argument"
            logger.debug(error_msg)
            new_messages.append(
                ToolMessage(
                    content=error_msg,
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            return new_messages, None
        if tool_name == "write_file" and (
            "content" not in tool_args or tool_args.get("content") is None
        ):
            error_msg = "Error: Tool write_file requires 'content' argument"
            logger.debug(error_msg)
            new_messages.append(
                ToolMessage(
                    content=error_msg,
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            return new_messages, None

    async def _try_inline_approval(
        kind: str,
        confirmation_key: str,
        summary: str,
        detail: str = "",
    ) -> Optional[Tuple[List, Optional[Dict]]]:
        """若当前处于交互式 REPL 且安装了原地审批处理器，现场询问并立即重试或回流拒绝理由。

        返回 None 表示未安装原地处理器，调用方继续走传统 WAITING_CONFIRMATION 挂起通道。
        """
        from ...cli.approval import ApprovalRequest, get_inline_approval_handler
        from ...utils.confirmations import (
            approve_confirmation_permanently,
            temporary_approval_scope,
        )

        handler = get_inline_approval_handler()
        if handler is None:
            return None

        decision = await handler(
            ApprovalRequest(
                kind=kind,
                tool_name=tool_name,
                confirmation_key=confirmation_key,
                summary=summary,
                detail=detail,
            )
        )
        if decision.action == "deny":
            reason_note = f"（用户说明：{decision.reason}）" if decision.reason else ""
            new_messages.append(
                ToolMessage(
                    content=f"用户拒绝了本次 {tool_name} 操作{reason_note}。请调整方案或向用户说明替代做法。",
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            metrics_collector.record_tool_call(tool_name, success=False)
            return new_messages, None

        try:
            if decision.action == "allow_session":
                approve_confirmation_permanently(confirmation_key)
                if kind == "plan":
                    new_messages.append(
                        ToolMessage(
                            content="用户已批准计划，会话已切入执行模式（accept_edits），请按计划立即开始实施。",
                            name=tool_name,
                            tool_call_id=tool_call_id,
                            status="success",
                        )
                    )
                    metrics_collector.record_tool_call(tool_name, success=True)
                    return new_messages, None
                with trace_tool_call(tool_name, tool_args):
                    retry_result = await execute_tool(tool_name, tool_args)
            else:
                if kind == "plan":
                    approve_confirmation_permanently(confirmation_key)
                    new_messages.append(
                        ToolMessage(
                            content="用户已批准计划，会话已切入执行模式（accept_edits），请按计划立即开始实施。",
                            name=tool_name,
                            tool_call_id=tool_call_id,
                            status="success",
                        )
                    )
                    metrics_collector.record_tool_call(tool_name, success=True)
                    return new_messages, None
                with temporary_approval_scope(confirmation_key):
                    with trace_tool_call(tool_name, tool_args):
                        retry_result = await execute_tool(tool_name, tool_args)

            degr_manager.tool.record_success(tool_name)
            metrics_collector.record_tool_call(tool_name, success=True)
            new_messages.append(
                ToolMessage(
                    content=clip_tool_result(
                        str(retry_result), spill_to_file=True, tool_name=tool_name
                    ),
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="success",
                )
            )
            return new_messages, None
        except Exception as retry_err:
            logger.warning(
                "Inline-approved tool execution failed",
                tool_name=tool_name,
                error=str(retry_err),
            )
            metrics_collector.record_tool_call(tool_name, success=False)
            new_messages.append(
                ToolMessage(
                    content=f"Tool {tool_name} 确认后执行失败: {retry_err}",
                    name=tool_name,
                    tool_call_id=tool_call_id,
                    status="error",
                )
            )
            return new_messages, None

    try:
        # Trace tool execution
        with trace_tool_call(tool_name, tool_args):
            result = await execute_tool(tool_name, tool_args)

        logger.debug(
            "Tool result", tool_name=tool_name, result_preview=result[:200] if result else "None"
        )

        # Record tool success
        degr_manager.tool.record_success(tool_name)
        metrics_collector.record_tool_call(tool_name, success=True)

        new_messages.append(
            ToolMessage(
                content=clip_tool_result(str(result), spill_to_file=True, tool_name=tool_name),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
        )
        return new_messages, None

    except PathConfirmationRequired as e:
        inline = await _try_inline_approval(
            kind="path",
            confirmation_key=e.path,
            summary=f"访问工作区外路径：{e.path}",
            detail=e.reason,
        )
        if inline is not None:
            return inline

        # Path requires user confirmation
        from ._shared import StopReason

        logger.debug("Path confirmation required", path=e.path)
        new_messages.append(
            ToolMessage(
                content=f"路径确认请求：{e.path}\n\n原因：{e.reason}\n\n请回复 'yes' 或 'y' 确认访问此路径，或提供其他路径。",
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
        )
        return new_messages, {
            "stop_reason": StopReason.WAITING_CONFIRMATION,
            "pending_confirmation_path": e.path,
        }

    except McpConfirmationRequired as e:
        inline = await _try_inline_approval(
            kind="mcp",
            confirmation_key=f"mcp:{e.server}:{e.tool}",
            summary=f"调用 MCP 工具：{e.server}/{e.tool}",
            detail=f"参数：{json.dumps(tool_args, ensure_ascii=False)[:400]}",
        )
        if inline is not None:
            return inline

        # MCP 工具未放行：复用路径确认的状态机通道（P2）。
        from ._shared import StopReason

        logger.debug("MCP confirmation required", server=e.server, tool=e.tool)
        new_messages.append(
            ToolMessage(
                content=(
                    f"MCP 工具确认请求：{e.server}/{e.tool}\n\n"
                    "该 MCP 工具本次会话尚未放行。请回复 'yes' 或 'y' 放行"
                    "（本次会话内不再询问），或拒绝并改用其他方式。"
                ),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
        )
        return new_messages, {
            "stop_reason": StopReason.WAITING_CONFIRMATION,
            "pending_confirmation_path": f"mcp:{e.server}:{e.tool}",
        }

    except PermissionAskRequired as e:
        inline = await _try_inline_approval(
            kind="permission",
            confirmation_key=f"perm:{e.tool}:{e.arg}",
            summary=f"{e.tool}({e.arg})" if e.arg else e.tool,
            detail="命中权限确认规则（confirm/ask），需批准后继续执行。",
        )
        if inline is not None:
            return inline

        # 权限裁决为 ask（P3-2）：同一确认通道，键 perm:<tool>:<arg>。
        from ._shared import StopReason

        logger.debug("permission ask required", tool=e.tool, arg=e.arg)
        arg_hint = f"\n参数：{e.arg}" if e.arg else ""
        new_messages.append(
            ToolMessage(
                content=(
                    f"权限确认请求：工具 {e.tool}{arg_hint}\n\n"
                    "该调用命中 ask 权限规则。请回复 'yes' 或 'y' 放行"
                    "（本次会话内对同参数不再询问），或拒绝并改用其他方式。"
                ),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
        )
        return new_messages, {
            "stop_reason": StopReason.WAITING_CONFIRMATION,
            "pending_confirmation_path": f"perm:{e.tool}:{e.arg}",
        }

    except PlanApprovalRequired as e:
        inline = await _try_inline_approval(
            kind="plan",
            confirmation_key="plan",
            summary="执行计划审批（exit_plan_mode）",
            detail=e.plan[:2000] + ("…" if len(e.plan) > 2000 else ""),
        )
        if inline is not None:
            return inline

        # plan 审批（收敛批次③C）：同一确认通道，键 "plan"；用户 yes 后
        # route_confirmation_key 切到 accept_edits，模型随即执行已批准的计划
        from ._shared import StopReason

        logger.debug("plan approval required")
        preview = e.plan[:2000] + ("…" if len(e.plan) > 2000 else "")
        new_messages.append(
            ToolMessage(
                content=(
                    "计划已提交，等待用户审批：\n\n"
                    f"{preview}\n\n"
                    "请回复 'yes' 或 'y' 批准计划并开始执行（会话切换到执行模式），"
                    "或回复修改意见留在 plan 模式修订。"
                ),
                name=tool_name,
                tool_call_id=tool_call_id,
                status="success",
            )
        )
        return new_messages, {
            "stop_reason": StopReason.WAITING_CONFIRMATION,
            "pending_confirmation_path": "plan",
        }

    except (FileNotFoundError, PermissionError, OSError) as e:
        # File system errors
        logger.debug("File system error", tool_name=tool_name, error=str(e))
        degr_manager.tool.record_failure(tool_name, f"File system error: {e}")
        metrics_collector.record_tool_call(tool_name, success=False)
        new_messages.append(
            ToolMessage(
                content=f"Tool {tool_name} 文件系统错误: {e}",
                name=tool_name,
                tool_call_id=tool_call_id,
                status="error",
            )
        )
        return new_messages, None

    except (ValueError, TypeError, KeyError) as e:
        # Parameter errors
        logger.debug("Parameter error", tool_name=tool_name, error=str(e))
        degr_manager.tool.record_failure(tool_name, f"Parameter error: {e}")
        metrics_collector.record_tool_call(tool_name, success=False)
        new_messages.append(
            ToolMessage(
                content=f"Tool {tool_name} 参数错误: {e}",
                name=tool_name,
                tool_call_id=tool_call_id,
                status="error",
            )
        )
        return new_messages, None

    except asyncio.TimeoutError:
        # Timeout errors
        logger.debug("Tool timeout", tool_name=tool_name)
        degr_manager.tool.record_failure(tool_name, "Timeout")
        metrics_collector.record_tool_call(tool_name, success=False)
        new_messages.append(
            ToolMessage(
                content=f"Tool {tool_name} 执行超时",
                name=tool_name,
                tool_call_id=tool_call_id,
                status="error",
            )
        )
        return new_messages, None

    except Exception as e:
        # Other unknown errors
        logger.error("Unexpected tool error", exc_info=True, tool_name=tool_name, error=str(e))
        degr_manager.tool.record_failure(tool_name, f"Unexpected error: {type(e).__name__}")
        metrics_collector.record_tool_call(tool_name, success=False)
        new_messages.append(
            ToolMessage(
                content=f"Tool {tool_name} 执行失败，请检查参数或重试",
                name=tool_name,
                tool_call_id=tool_call_id,
                status="error",
            )
        )
        return new_messages, None


def setup_token_counter():
    """Set up token counter with settings.

    Returns:
        Configured TokenCounter instance
    """
    token_counter = get_token_counter(settings.default_model)
    token_counter.budget_ratio = settings.token_budget_ratio
    token_counter.warn_ratio = settings.token_warn_ratio
    if settings.token_strategy == "truncate":
        token_counter.strategy = TokenLimitStrategy.TRUNCATE
    elif settings.token_strategy == "summarize":
        token_counter.strategy = TokenLimitStrategy.SUMMARIZE
    else:
        token_counter.strategy = TokenLimitStrategy.WARN
    return token_counter
