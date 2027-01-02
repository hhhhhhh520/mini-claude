"""Act node: Call LLM and execute tools."""

import asyncio
import json
from typing import Any, Dict, List, Tuple

from ._shared import (
    AgentState,
    StopReason,
    AIMessage,
    get_rate_limiter,
    get_all_tools,
    convert_tools_to_litellm,
    get_degradation_manager,
    build_system_messages,
    settings,
    logger,
    get_llm_provider,
)
from ._act_helpers import (
    convert_message,
    handle_token_budget,
    parse_tool_calls,
    execute_single_tool,
    setup_token_counter,
)


async def act_node(state: AgentState) -> dict:
    """Act 节点：调用 LLM 并执行工具（不在这里决定是否继续，交给 observe_node）。"""
    messages = list(state["messages"])
    logger.debug("act_node: messages count", count=len(messages))

    # Rate limit check
    rate_limiter = get_rate_limiter()
    session_id = state.get("session_id", "default")
    if not rate_limiter.check_limit(session_id):
        retry_after = rate_limiter.get_retry_after(session_id)
        remaining = rate_limiter.get_remaining(session_id)
        logger.warning(
            "act_node: rate limit exceeded",
            session_id=session_id,
            retry_after=retry_after,
            remaining=remaining,
        )
        return {
            "messages": [
                AIMessage(
                    content=f"请求频率超限，请等待 {int(retry_after)} 秒后再试。\n"
                    f"当前限制：每分钟 {settings.rate_limit_requests_per_minute} 次请求。\n"
                    f"剩余配额：{remaining} 次。"
                )
            ],
            "stop_reason": StopReason.ERROR,
        }

    # Get available tools：子代理按显式白名单过滤全量注册表；主代理默认取精炼核心集（+MCP）
    allowed_tools = state.get("allowed_tools")
    if allowed_tools:
        tools = [t for t in get_all_tools() if t.get("name") in allowed_tools]
    else:
        from ...tools import get_llm_tools

        tools = get_llm_tools(include_tasks=bool(state.get("tasks")))
    litellm_tools = convert_tools_to_litellm(tools)

    # Convert messages & check token budget
    litellm_messages = [convert_message(m) for m in messages]
    token_counter = setup_token_counter()
    messages, litellm_messages = await handle_token_budget(
        messages, litellm_messages, token_counter, thread_id=state.get("thread_id", "")
    )

    # 系统提示、skills 与 hook_context 每次调用前置，不进持久化历史
    litellm_messages = (
        build_system_messages(hook_context=state.get("hook_context") or "") + litellm_messages
    )

    try:
        degr_manager = get_degradation_manager()
        backoff = degr_manager.backoff
        max_retries = backoff.max_retries

        content, raw_tool_calls = await _call_llm_with_retry(
            state,
            litellm_messages,
            litellm_tools,
            max_retries,
            backoff,
        )

        tool_calls = parse_tool_calls(raw_tool_calls)
        logger.debug("act_node: tool_calls", tool_calls=tool_calls)

        ai_message = AIMessage(content=content or "", tool_calls=tool_calls)
        new_messages = [ai_message]

        if tool_calls:
            new_messages, early_return, state_extras = await _execute_tools(
                tool_calls,
                degr_manager,
                new_messages,
                tasks=state.get("tasks") or [],
            )

            result = {"messages": new_messages}

            if early_return:
                result.update(early_return)

                if early_return.get("stop_reason") == StopReason.WAITING_CONFIRMATION:
                    try:
                        last = new_messages[-1] if new_messages else None
                        notice = getattr(last, "content", "") or "工具请求确认"
                        from ...hooks.dispatcher import get_hook_dispatcher

                        await get_hook_dispatcher().dispatch_notification(
                            str(notice)[:300],
                            thread_id=state.get("thread_id", ""),
                        )
                    except Exception as hook_err:
                        logger.debug("notification hook failed", error=str(hook_err))

            if state_extras:
                result.update(state_extras)

            return result

        logger.debug("act_node: returning messages", count=len(new_messages))
        return {"messages": new_messages}

    except Exception as e:
        logger.error(
            "act_node EXCEPTION",
            exc_info=(settings.log_level == "DEBUG"),
            error=str(e),
        )
        err_detail = str(e).strip()
        err_short = f"{type(e).__name__}: {err_detail[:300]}" if err_detail else type(e).__name__
        err_lower = err_short.lower()
        non_retryable = any(
            kw in err_lower
            for kw in (
                "400",
                "401",
                "402",
                "403",
                "404",
                "badrequesterror",
                "notfounderror",
                "authenticationerror",
                "invalid_api_key",
                "invalid_request_error",
                "model_disabled",
                "model_not_found",
                "模型已关闭",
                "模型不存在",
                "insufficient_balance",
                "余额不足",
                "permissiondenied",
            )
        )
        if non_retryable:
            is_model_err = any(
                kw in err_lower
                for kw in ("model_disabled", "model_not_found", "模型已关闭", "模型不存在")
            )
            hint = (
                "\n💡 可在 REPL 内输入 `/model <可用模型名>` 立即切换，或在 `.env` 中修改 `DEFAULT_MODEL`。"
                if is_model_err
                else ""
            )
            return {
                "messages": [AIMessage(content=f"模型调用失败：{err_short}{hint}")],
                "errors": [f"Act error: {err_short}{hint}"],
                "retry_count": 3,
                "stop_reason": StopReason.ERROR,
            }
        return {
            "messages": [AIMessage(content=f"执行过程中发生错误：{err_short}")],
            "errors": [f"Act error: {err_short}"],
            "stop_reason": StopReason.ERROR,
        }


async def _call_llm_with_retry(
    state,
    litellm_messages: List[Dict],
    litellm_tools: List,
    max_retries: int,
    backoff,
) -> tuple:
    """Call LLM with retry logic on transient connection/timeout errors."""
    content = ""
    raw_tool_calls = None

    for attempt in range(max_retries + 1):
        try:
            local_provider = get_llm_provider()
            current_model = getattr(local_provider, "model", None) or settings.default_model

            from ...llm.cost import extract_usage_dict, get_cost_tracker

            use_streaming = settings.streaming_enabled and not state.get("is_subagent", False)
            usage_dict = None

            if use_streaming:
                result = await _streaming_llm_call(
                    local_provider,
                    litellm_messages,
                    litellm_tools,
                    max_tokens=settings.llm_max_tokens,
                )
                content = result.get("content", "")
                raw_tool_calls = result.get("tool_calls")
                usage_dict = result.get("usage")
            else:
                response = await local_provider.chat(
                    messages=litellm_messages,
                    tools=litellm_tools if litellm_tools else None,
                    tool_choice="auto",
                    max_tokens=settings.llm_max_tokens,
                )
                message = response.choices[0].message
                content = message.content or ""
                raw_tool_calls = message.tool_calls if hasattr(message, "tool_calls") else None
                usage_dict = extract_usage_dict(getattr(response, "usage", None))

            if usage_dict:
                get_cost_tracker().record(current_model, usage_dict)

            backoff.reset()
            break

        except (ConnectionError, TimeoutError, asyncio.TimeoutError) as e:
            logger.warning("LLM call failed, attempting retry", error=str(e), attempt=attempt)
            if attempt < max_retries:
                await backoff.wait()
                continue
            logger.error("All LLM retries failed", error=str(e))
            raise RuntimeError(f"LLM 调用失败，已尝试 {max_retries} 次重试：{e}")

        except Exception as e:
            logger.error("LLM call unexpected error", error=str(e))
            raise

    return content, raw_tool_calls


async def _streaming_llm_call(
    local_provider,
    litellm_messages: List[Dict],
    litellm_tools: List,
    max_tokens: int = 8192,
) -> Dict:
    """Make streaming LLM call."""
    import inspect
    from ...cli.display import display

    def stream_callback(token: str):
        display.stream_token(token)

    def tool_stream_callback(event_type: str, data: str):
        if event_type == "name":
            display.show_tool_call_start(data)
        elif event_type == "args":
            display.stream_tool_args(data)

    kwargs: Dict[str, Any] = {
        "messages": litellm_messages,
        "tools": litellm_tools if litellm_tools else None,
        "tool_choice": "auto",
        "max_tokens": max_tokens,
        "stream_callback": stream_callback,
        "tool_stream_callback": tool_stream_callback,
    }

    reasoning_fn = getattr(display, "stream_reasoning", None)
    if callable(reasoning_fn) and getattr(settings, "show_reasoning", True):
        try:
            sig = inspect.signature(local_provider.chat_stream_with_tools)
            accepts_reasoning = "reasoning_callback" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if accepts_reasoning:
                kwargs["reasoning_callback"] = reasoning_fn
        except (TypeError, ValueError):
            pass

    result = await local_provider.chat_stream_with_tools(**kwargs)
    display.end_stream()
    return result


# 只读且无共享写副作用的并发安全工具集合：同轮多调用按批并行执行（asyncio.gather），
# 写文件/命令/任务/记忆等有状态工具仍严格串行。
CONCURRENCY_SAFE_TOOLS = frozenset(
    {
        "read_file",
        "list_dir",
        "search_files",
        "search_content",
        "repo_map",
        "web_search",
        "web_fetch",
        "list_locks",
        "task_list",
        "task_get",
        "list_agents",
        "mcp_list_resources",
        "mcp_read_resource",
        "mcp_list_prompts",
        "mcp_get_prompt",
    }
)


def _partition_tool_batches(tool_calls: List[Dict]) -> List[Tuple[str, List[Tuple[int, Dict]]]]:
    """将单轮 tool_calls 按顺序切分为并行只读批与串行写批，保持原调用顺序不变。"""
    batches: List[Tuple[str, List[Tuple[int, Dict]]]] = []
    idx = 0
    total = len(tool_calls)
    while idx < total:
        tc = tool_calls[idx]
        if tc.get("name") in CONCURRENCY_SAFE_TOOLS:
            run: List[Tuple[int, Dict]] = []
            while idx < total and tool_calls[idx].get("name") in CONCURRENCY_SAFE_TOOLS:
                run.append((idx, tool_calls[idx]))
                idx += 1
            mode = "parallel" if len(run) > 1 else "sequential"
            batches.append((mode, run))
        else:
            batches.append(("sequential", [(idx, tc)]))
            idx += 1
    return batches


def _normalize_tool_args(tool_name: str, tool_args: Any) -> Dict:
    if isinstance(tool_args, str):
        try:
            return json.loads(tool_args)
        except json.JSONDecodeError as e:
            logger.warning(
                "Failed to parse tool args in execute loop", tool_name=tool_name, error=str(e)
            )
            return {
                "_parse_error": f"JSON 解析失败: {str(e)}",
                "_raw_args": tool_args[:500],
            }
    return tool_args if isinstance(tool_args, dict) else {}


def _pad_remaining_tool_calls(new_messages: List, remaining_calls: List[Dict]) -> None:
    """批量中途挂起时，为剩余未执行的 tool_call_id 补齐占位 ToolMessage（防网关 400）。"""
    from langchain_core.messages import ToolMessage

    for remaining_tc in remaining_calls:
        new_messages.append(
            ToolMessage(
                content="因前序工具等待确认或中断，本次调用已暂缓，待确认后可重新执行。",
                name=remaining_tc.get("name", ""),
                tool_call_id=remaining_tc.get("id", ""),
                status="success",
            )
        )


async def _execute_tools(
    tool_calls: List[Dict],
    degr_manager,
    new_messages: List,
    tasks: List[Dict] = None,
) -> tuple:
    """Execute tool calls (parallel batches for contiguous read-only calls, sequential otherwise)."""
    from ...tools.todos import validate_todos
    from ...cli.display import display

    state_extras: Dict = {}
    current_tasks = list(tasks or [])

    for mode, batch in _partition_tool_batches(tool_calls):
        if mode == "parallel":
            logger.debug("Executing read-only tool batch in parallel", count=len(batch))

            async def _run_ro(tc_idx: int, tc: Dict):
                t_name = tc["name"]
                t_args = _normalize_tool_args(t_name, tc["args"])
                local_msgs: List = []
                _, st_upd = await execute_single_tool(
                    t_name,
                    t_args,
                    degr_manager,
                    local_msgs,
                    tool_call_id=tc.get("id", ""),
                    tasks=current_tasks,
                    state_extras=None,
                )
                return tc_idx, tc, local_msgs, st_upd

            results = await asyncio.gather(*(_run_ro(i, tc) for i, tc in batch))
            first_early = None
            for _, tc, local_msgs, st_upd in results:
                new_messages.extend(local_msgs)
                if local_msgs and not st_upd:
                    last_msg = local_msgs[-1]
                    content = last_msg.content if hasattr(last_msg, "content") else str(last_msg)
                    if content:
                        display.show_tool_result(str(content)[:500])
                if st_upd and first_early is None:
                    first_early = st_upd

            if first_early is not None:
                last_done_idx = batch[-1][0]
                _pad_remaining_tool_calls(new_messages, tool_calls[last_done_idx + 1 :])
                if state_extras:
                    first_early = {**state_extras, **first_early}
                return new_messages, first_early, state_extras
            continue

        # Sequential execution for single calls and mutating/stateful tools
        for i, tool_call in batch:
            tool_name = tool_call["name"]
            tool_args = _normalize_tool_args(tool_name, tool_call["args"])

            logger.debug("Executing tool", index=i + 1, total=len(tool_calls), tool_name=tool_name)

            new_messages, state_update = await execute_single_tool(
                tool_name,
                tool_args,
                degr_manager,
                new_messages,
                tool_call_id=tool_call.get("id", ""),
                tasks=current_tasks,
                state_extras=state_extras,
            )

            if "tasks" in state_extras:
                current_tasks = state_extras["tasks"]
                display.show_tasks(current_tasks)

            if (
                tool_name == "todo_write"
                and isinstance(tool_args, dict)
                and not tool_args.get("_parse_error")
            ):
                todos = tool_args.get("todos")
                if validate_todos(todos) == []:
                    state_extras["todos"] = todos
                    display.show_todos(todos)

            if new_messages:
                last_msg = new_messages[-1]
                content = last_msg.content if hasattr(last_msg, "content") else str(last_msg)
                if content and not state_update:
                    display.show_tool_result(str(content)[:500])

            if state_update:
                _pad_remaining_tool_calls(new_messages, tool_calls[i + 1 :])
                if state_extras:
                    state_update = {**state_extras, **state_update}
                return new_messages, state_update, state_extras

    return new_messages, None, state_extras
