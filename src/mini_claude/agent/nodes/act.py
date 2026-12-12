"""Act node: Call LLM and execute tools."""

import asyncio
import json
import time
from typing import Dict, List

from ._shared import (
    AgentState,
    StopReason,
    AIMessage,
    get_rate_limiter,
    get_all_tools,
    convert_tools_to_litellm,
    get_degradation_manager,
    get_metrics_collector,
    build_system_messages,
    settings,
    trace_agent_node,
    trace_tool_call,
    trace_llm_call,
    logger,
    get_llm_provider,
    LLMProvider,
)
from ._act_helpers import (
    convert_message,
    handle_token_budget,
    parse_tool_calls,
    execute_single_tool,
    setup_token_counter,
)


def _update_plan_step_status(execution_plan: Dict, step_index: int, status: str) -> Dict:
    """Update execution plan step status.

    Args:
        execution_plan: Serialized execution plan
        step_index: Step index to update
        status: New status (pending/running/completed/failed)

    Returns:
        Updated execution plan
    """
    if not execution_plan or step_index >= len(execution_plan.get("steps", [])):
        return execution_plan

    updated_plan = dict(execution_plan)
    updated_steps = list(updated_plan.get("steps", []))

    if step_index < len(updated_steps):
        updated_steps[step_index] = dict(updated_steps[step_index])
        updated_steps[step_index]["status"] = status

    updated_plan["steps"] = updated_steps
    return updated_plan


def _get_plan_progress_message(execution_plan: Dict, step_index: int) -> str:
    """Get progress message for current step."""
    if not execution_plan:
        return ""

    steps = execution_plan.get("steps", [])
    if step_index < len(steps):
        step = steps[step_index]
        return f"[步骤 {step_index + 1}/{len(steps)}] {step.get('description', '执行中')}"
    return ""


async def act_node(state: AgentState) -> dict:
    """Act 节点：调用 LLM 并执行工具

    职责：
    1. 调用 LLM 获取响应
    2. 执行工具调用
    3. 收集结果

    注意：不在这里决定是否继续，交给 observe_node

    Returns:
        部分状态更新
    """
    with trace_agent_node("act", state["iteration"]) as span:
        messages = list(state["messages"])
        logger.debug("act_node: messages count", count=len(messages))

        if span:
            span.set_attribute("messages_count", len(messages))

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
            if span:
                span.set_attribute("rate_limit_exceeded", True)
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

        # Convert messages
        litellm_messages = [convert_message(m) for m in messages]

        # Token budget check
        token_counter = setup_token_counter()
        messages, litellm_messages = await handle_token_budget(
            messages, litellm_messages, token_counter, thread_id=state.get("thread_id", "")
        )

        # 系统提示与 skills 不进受压缩/持久化的对话历史，而是在每次 LLM 调用时前置：
        # 永远完整（不会被摘要/截断吃掉）、永远在最前、且不参与 add-reducer，
        # 从根上避免 think 注入系统消息导致的重复与顺序错乱。
        # hook_context（UserPromptSubmit 注入）同通道：回合级、不进持久化历史。
        litellm_messages = (
            build_system_messages(hook_context=state.get("hook_context") or "") + litellm_messages
        )

        try:
            degr_manager = get_degradation_manager()
            metrics_collector = get_metrics_collector()
            request_start_time = metrics_collector.record_request_start()
            backoff = degr_manager.backoff
            max_retries = backoff.max_retries

            # LLM call with retry
            content, raw_tool_calls = await _call_llm_with_retry(
                state,
                litellm_messages,
                litellm_tools,
                degr_manager,
                metrics_collector,
                span,
                max_retries,
                backoff,
            )

            # Parse tool calls
            tool_calls = parse_tool_calls(raw_tool_calls)
            logger.debug("act_node: tool_calls", tool_calls=tool_calls)

            if span:
                span.set_attribute("tool_calls_count", len(tool_calls))

            # Build AI message
            ai_message = AIMessage(content=content or "", tool_calls=tool_calls)
            new_messages = [ai_message]

            # Get execution plan state
            execution_plan = state.get("execution_plan")
            current_step_index = state.get("current_step_index", 0)

            # Execute tools with plan progress tracking
            if tool_calls:
                # Update plan step to RUNNING if we have a plan
                updated_plan = None
                if execution_plan:
                    updated_plan = _update_plan_step_status(
                        execution_plan, current_step_index, "running"
                    )
                    progress_msg = _get_plan_progress_message(updated_plan, current_step_index)
                    if progress_msg:
                        logger.info("act_node: plan progress", progress=progress_msg)

                new_messages, early_return, step_success, state_extras = await _execute_tools(
                    tool_calls,
                    degr_manager,
                    metrics_collector,
                    new_messages,
                    span,
                    execution_plan=updated_plan or execution_plan,
                    step_index=current_step_index,
                    tasks=state.get("tasks") or [],
                )

                # Update plan step status based on result
                if updated_plan:
                    new_status = "completed" if step_success else "failed"
                    updated_plan = _update_plan_step_status(
                        updated_plan, current_step_index, new_status
                    )
                    # Advance to next step
                    next_step_index = current_step_index + 1

                # Build result with messages and plan updates
                result = {"messages": new_messages}
                if updated_plan:
                    result["execution_plan"] = updated_plan
                    result["current_step_index"] = next_step_index

                # Merge early_return fields if present
                if early_return:
                    result.update(early_return)

                    # Notification hook（P5 对齐 Claude Code）：需要用户注意的时刻
                    # （工具请求确认）触发，只通知不判断，任何异常吞掉不阻断主链路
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

                # 工具执行产生的状态增量（如 todo_write 全量清单）。
                # todos 是全量替换语义（无 reducer），direct update 覆盖旧值。
                if state_extras:
                    result.update(state_extras)

                return result

            logger.debug("act_node: returning messages", count=len(new_messages))

            request_duration = time.time() - request_start_time
            metrics_collector.record_request_end(success=True, duration=request_duration)

            if span:
                span.set_attribute("request_duration_ms", request_duration * 1000)

            return {"messages": new_messages}

        except Exception as e:
            logger.error("act_node EXCEPTION", exc_info=True, error=str(e))
            try:
                request_duration = time.time() - request_start_time
                metrics_collector.record_request_end(
                    success=False,
                    duration=request_duration,
                    error_type=type(e).__name__,
                )
            except (NameError, UnboundLocalError):
                pass  # metrics 初始化就失败了，无法记录
            if span:
                span.set_attribute("error", str(e))
            err_detail = str(e).strip()
            err_short = (
                f"{type(e).__name__}: {err_detail[:300]}" if err_detail else type(e).__name__
            )
            err_lower = err_short.lower()
            non_retryable = any(
                kw in err_lower
                for kw in (
                    "401",
                    "402",
                    "403",
                    "authenticationerror",
                    "invalid_api_key",
                    "insufficient_balance",
                    "余额不足",
                    "permissiondenied",
                )
            )
            if non_retryable:
                return {
                    "messages": [AIMessage(content=f"模型调用失败：{err_short}")],
                    "errors": [f"Act error: {err_short}"],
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
    degr_manager,
    metrics_collector,
    span,
    max_retries: int,
    backoff,
) -> tuple:
    """Call LLM with retry logic.

    Returns:
        Tuple of (content, raw_tool_calls)
    """
    content = ""
    raw_tool_calls = None
    response = None

    for attempt in range(max_retries + 1):
        try:
            current_model = degr_manager.model.get_current_model()
            if current_model != settings.default_model:
                local_provider = LLMProvider(model=current_model)
                logger.info("Using degraded model", model=current_model, attempt=attempt)
                if span:
                    span.set_attribute("degraded_model", current_model)
            else:
                local_provider = get_llm_provider()

            if span:
                span.set_attribute("model", current_model)

            with trace_llm_call(current_model, len(litellm_messages)) as llm_span:
                use_streaming = settings.streaming_enabled and not state.get("is_subagent", False)

                if use_streaming:
                    result = await _streaming_llm_call(
                        local_provider,
                        litellm_messages,
                        litellm_tools,
                        max_tokens=settings.llm_max_tokens,
                    )
                    content = result.get("content", "")
                    raw_tool_calls = result.get("tool_calls")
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

                if llm_span and hasattr(response, "usage") and response.usage:
                    llm_span.set_attribute("llm.prompt_tokens", response.usage.prompt_tokens)
                    llm_span.set_attribute(
                        "llm.completion_tokens", response.usage.completion_tokens
                    )
                    metrics_collector.record_token_usage(response.usage.prompt_tokens, "input")
                    metrics_collector.record_token_usage(response.usage.completion_tokens, "output")

            degr_manager.model.record_success(current_model)
            backoff.reset()
            break

        except (ConnectionError, TimeoutError, asyncio.TimeoutError) as e:
            logger.warning("LLM call failed, attempting retry", error=str(e), attempt=attempt)
            if attempt < max_retries:
                degr_manager.model.record_failure(current_model, str(e))
                await backoff.wait()
                continue
            else:
                logger.error("All LLM retries failed", error=str(e))
                if span:
                    span.set_attribute("llm_error", str(e))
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
    """Make streaming LLM call.

    Returns:
        Dict with 'content' and 'tool_calls' keys
    """
    from ...cli.display import display

    def stream_callback(token: str):
        display.stream_token(token)

    def tool_stream_callback(event_type: str, data: str):
        if event_type == "name":
            display.show_tool_call_start(data)
        elif event_type == "args":
            display.stream_tool_args(data)

    result = await local_provider.chat_stream_with_tools(
        messages=litellm_messages,
        tools=litellm_tools if litellm_tools else None,
        tool_choice="auto",
        max_tokens=max_tokens,
        stream_callback=stream_callback,
        tool_stream_callback=tool_stream_callback,
    )
    display.end_stream()
    return result


async def _execute_tools(
    tool_calls: List[Dict],
    degr_manager,
    metrics_collector,
    new_messages: List,
    span,
    execution_plan: Dict = None,
    step_index: int = 0,
    tasks: List[Dict] = None,
) -> tuple:
    """Execute tool calls.

    Args:
        tool_calls: List of tool calls to execute
        degr_manager: Degradation manager
        metrics_collector: Metrics collector
        new_messages: List to append result messages to
        span: Tracing span
        execution_plan: Current execution plan (for progress display)
        step_index: Current step index (for progress display)
        tasks: state.tasks 基线（Task v2 工具的变更起点；轮内有变更时
            current_tasks 就地推进，后续调用看到前序变更）

    Returns:
        Tuple of (updated_messages, early_return_dict or None, step_success, state_extras)
        state_extras: 工具执行产生的非消息状态增量（如 todo_write 的全量清单、
        task_* 的变更后清单），由 act_node 合并进返回值。
        工具本身拿不到 state，这是既有架构的写入通道。
    """
    from ...tools.todos import validate_todos
    from ...cli.display import display

    step_success = True  # Assume success unless a tool fails
    state_extras: Dict = {}
    current_tasks = list(tasks or [])

    for i, tool_call in enumerate(tool_calls):
        tool_name = tool_call["name"]
        tool_args = tool_call["args"]

        if isinstance(tool_args, str):
            try:
                tool_args = json.loads(tool_args)
            except json.JSONDecodeError as e:
                logger.warning(
                    "Failed to parse tool args in execute loop", tool_name=tool_name, error=str(e)
                )
                tool_args = {
                    "_parse_error": f"JSON 解析失败: {str(e)}",
                    "_raw_args": tool_args[:500],
                }

        logger.debug("Executing tool", index=i + 1, total=len(tool_calls), tool_name=tool_name)

        # Display plan progress if available
        if execution_plan and i == 0:
            progress_msg = _get_plan_progress_message(execution_plan, step_index)
            if progress_msg:
                display.show_info(progress_msg)

        new_messages, state_update = await execute_single_tool(
            tool_name,
            tool_args,
            degr_manager,
            metrics_collector,
            trace_tool_call,
            new_messages,
            tool_call_id=tool_call.get("id", ""),
            tasks=current_tasks,
            state_extras=state_extras,
        )

        # task_*：清单变更进 state_extras 后，轮内基线就地推进 +
        # 当场渲染（与 todo_write 的 show_todos 同款）
        if "tasks" in state_extras:
            current_tasks = state_extras["tasks"]
            display.show_tasks(current_tasks)

        # todo_write：清单校验通过时全量替换进 state，并当场渲染给用户。
        # 校验失败时工具已返回 Error 文本回流给 LLM 自纠，state 不动。
        if (
            tool_name == "todo_write"
            and isinstance(tool_args, dict)
            and not tool_args.get("_parse_error")
        ):
            todos = tool_args.get("todos")
            if validate_todos(todos) == []:
                state_extras["todos"] = todos
                display.show_todos(todos)

        # Display tool result to user so they can see what happened
        if new_messages:
            last_msg = new_messages[-1]
            content = last_msg.content if hasattr(last_msg, "content") else str(last_msg)
            if content and not state_update:
                display.show_tool_result(str(content)[:500])

        # Check if tool execution failed
        if state_update and state_update.get("stop_reason") == StopReason.ERROR:
            step_success = False

        if state_update:
            # 批量 tool_calls 中途挂起（如等待确认）时，必须为剩余未执行的
            # tool_call_id 补齐占位 ToolMessage，保持 assistant.tool_calls 与
            # role=tool 消息严格 1:1 配对，防止下一轮续跑触发网关 400 协议报错。
            from langchain_core.messages import ToolMessage

            for remaining_tc in tool_calls[i + 1 :]:
                new_messages.append(
                    ToolMessage(
                        content="因前序工具等待确认或中断，本次调用已暂缓，待确认后可重新执行。",
                        name=remaining_tc.get("name", ""),
                        tool_call_id=remaining_tc.get("id", ""),
                        status="success",
                    )
                )
            # 提前返回（确认/错误）也要带上已产生的状态增量，不丢已完成的 todo 提交
            if state_extras:
                state_update = {**state_extras, **state_update}
            return new_messages, state_update, step_success, state_extras

    return new_messages, None, step_success, state_extras
