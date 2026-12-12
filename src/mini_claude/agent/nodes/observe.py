"""Observe node: Observe results and decide next steps."""

from typing import Optional, Tuple

from ._shared import (
    AgentState,
    StopReason,
    HumanMessage,
    AIMessage,
    ToolMessage,
    get_max_iterations,
    trace_agent_node,
    logger,
)

# 执行层捕获异常时使用的固定中文前缀（见 _act_helpers.py 的 except 分支）。
# 它们是本项目代码自己产生的，不是工具输出正文，因此可安全地作为错误信号。
_TOOL_EXCEPTION_MARKERS = (
    "文件系统错误",
    "参数错误",
    "执行超时",
    "执行失败",
    "被跳过",
)


def _is_tool_result_message(msg) -> bool:
    """判断一条消息是否是工具结果。

    ISSUE-026 起新协议下工具结果是 ``ToolMessage``；旧 checkpoint 里是
    带 name 的 ``HumanMessage``（兼容 /resume 恢复的历史会话）。
    """
    if isinstance(msg, ToolMessage):
        return True
    return isinstance(msg, HumanMessage) and getattr(msg, "name", None) and bool(msg.name)


def _is_tool_error_message(msg) -> bool:
    """结构化判断一条工具消息是否代表真正的工具错误.

    刻意不做「正文含某关键词」式的嗅探：
      a) ToolMessage.status == "error"：执行层统一标错（ISSUE-026 起的结构化信号）；
      b) 工具返回值本身以 Error 开头（工具层以字符串报告失败的约定）；
      c) 旧格式 "Tool {name} result: Error..."：只看包裹边界之后的起始，
         兼容 /resume 恢复的旧 checkpoint；
      d) 执行层捕获的异常：固定中文前缀出现在消息开头附近。
    """
    if isinstance(msg, ToolMessage):
        if msg.status == "error":
            return True
        content = str(msg.content)
        if content.lower().startswith("error"):
            return True
        return any(marker in content[:40] for marker in _TOOL_EXCEPTION_MARKERS)

    if not (isinstance(msg, HumanMessage) and getattr(msg, "name", None)):
        return False
    content = msg.content
    if content.startswith("Error"):
        return True
    result_prefix = f"Tool {msg.name} result: "
    if content.startswith(result_prefix):
        return content[len(result_prefix) :].lstrip().lower().startswith("error")
    head = content[:40]
    return any(marker in head for marker in _TOOL_EXCEPTION_MARKERS)


def _get_current_step_messages(messages: list) -> Tuple[Optional[AIMessage], list]:
    """提取本步 act_node 产出的最后一条 AIMessage 及其之后的紧邻工具结果消息。

    只看本步产出，彻底杜绝旧滑窗（messages[-5:]）把历史工具错误重复捞出来
    反复触发误杀重试。
    """
    if not messages:
        return None, []

    last_ai_idx = None
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if isinstance(msg, AIMessage):
            last_ai_idx = idx
            break
        if isinstance(msg, HumanMessage) and not getattr(msg, "name", None):
            # 已经退回到用户输入，说明本轮还没有 AI 产出
            break

    if last_ai_idx is not None:
        ai_msg = messages[last_ai_idx]
        tail_tools = [m for m in messages[last_ai_idx + 1 :] if _is_tool_result_message(m)]
        return ai_msg, tail_tools

    # 兼容直接喂工具消息给 observe_node 的单元测试场景
    tail_tools = []
    for msg in reversed(messages):
        if _is_tool_result_message(msg):
            tail_tools.append(msg)
        else:
            break
    tail_tools.reverse()
    return None, tail_tools


async def observe_node(state: AgentState) -> dict:
    """Observe 节点：观察本步 act 结果，决定继续工具循环还是结束本回合

    职责（对齐 Claude Code 极简自然循环）：
    1. 保留 WAITING_CONFIRMATION / 系统级 ERROR 状态
    2. 检查迭代上限
    3. 本步有工具结果（无论成功还是工具返回 Error 文本）→ 回流给 LLM 自主决定下一步
       （不再把普通工具错误升级为全局 retry_count 熔断，也不做硬编码模板文件拦截）
    4. 本步无工具调用且 LLM 给出了最终文本回复 → TASK_COMPLETE 直接结束
    5. 既无工具结果也无有效 AI 回复 → IDLE_LOOP 结束
    """
    with trace_agent_node("observe", state["iteration"]) as span:
        messages = list(state["messages"])
        iteration = state["iteration"]

        logger.debug("observe_node: starting", iteration=iteration)

        if span:
            span.set_attribute("iteration", iteration)

        # 1. 保留等待用户确认或 act_node 显式设置的系统/LLM 级错误
        current_stop_reason = state.get("stop_reason", StopReason.CONTINUE)
        if current_stop_reason == StopReason.WAITING_CONFIRMATION:
            logger.debug("observe_node: preserving WAITING_CONFIRMATION state")
            if span:
                span.set_attribute("waiting_confirmation", True)
            return {}

        if current_stop_reason == StopReason.ERROR:
            logger.debug("observe_node: preserving act-level ERROR state")
            if span:
                span.set_attribute("has_errors", True)
            return {}

        # 2. 检查迭代限制
        max_iter = get_max_iterations(state)
        if iteration >= max_iter:
            logger.debug("observe_node: max iterations reached")
            if span:
                span.set_attribute("stop_reason", "max_iterations")
            return {"stop_reason": StopReason.MAX_ITERATIONS}

        # 3. 检查本步 act 产出的消息
        last_ai, step_tool_results = _get_current_step_messages(messages)
        has_tool_result = bool(step_tool_results)

        if span:
            span.set_attribute("has_tool_result", has_tool_result)

        if has_tool_result:
            logger.debug("observe_node: has tool results, continuing", count=len(step_tool_results))
            if span:
                span.set_attribute("stop_reason", "continue")

            # 子代理模式：成功的写文件操作后检查 SubagentStop hook 并收工；
            # 若写文件本身报错（如 old_text 未匹配），让子代理继续自纠而非提前收工。
            if state.get("is_subagent", False):
                for msg in reversed(step_tool_results):
                    if getattr(msg, "name", None) in ("write_file", "edit_file"):
                        if _is_tool_error_message(msg):
                            break
                        try:
                            from ...hooks.dispatcher import get_hook_dispatcher

                            (
                                blocked,
                                reason,
                            ) = await get_hook_dispatcher().dispatch_subagent_stop(
                                agent_id=state.get("thread_id", ""),
                                agent_task=state.get("current_task", ""),
                                result_summary=str(msg.content)[:500],
                                thread_id=state.get("thread_id", ""),
                            )
                        except Exception as hook_err:
                            logger.debug("subagent stop hook failed", error=str(hook_err))
                            blocked, reason = False, ""
                        if blocked:
                            logger.debug(
                                "observe_node: subagent stop blocked by hook", reason=reason
                            )
                            if span:
                                span.set_attribute("subagent_stop_blocked", True)
                            return {
                                "messages": [
                                    HumanMessage(
                                        content=(
                                            f"SubagentStop hook 阻断收工，请继续完成任务：{reason}"
                                        ),
                                        name="subagent_stop_hook",
                                    )
                                ],
                                "stop_reason": StopReason.CONTINUE,
                                "errors": [],
                                "retry_count": 0,
                            }
                        logger.debug("observe_node: subagent completed write operation")
                        if span:
                            span.set_attribute("stop_reason", "subagent_complete")
                        return {
                            "stop_reason": StopReason.TASK_COMPLETE,
                            "errors": [],
                            "retry_count": 0,
                        }
                    break

            # 工具结果（含工具自身返回的可恢复 Error）直接交回 LLM 下一轮自主处理，
            # 并清空历史系统级错误计数，避免之前偶发重试残留。
            return {
                "stop_reason": StopReason.CONTINUE,
                "errors": [],
                "retry_count": 0,
            }

        # 4. 本步无工具调用：若 LLM 给出了文本回复，本回合即完成
        if last_ai is not None and (last_ai.content or "").strip():
            # 只读探索/调研型子代理通过输出总结文本收工时，同样触发 SubagentStop hook
            if state.get("is_subagent", False):
                try:
                    from ...hooks.dispatcher import get_hook_dispatcher

                    blocked, reason = await get_hook_dispatcher().dispatch_subagent_stop(
                        agent_id=state.get("thread_id", ""),
                        agent_task=state.get("current_task", ""),
                        result_summary=str(last_ai.content)[:500],
                        thread_id=state.get("thread_id", ""),
                    )
                except Exception as hook_err:
                    logger.debug("subagent stop hook failed", error=str(hook_err))
                    blocked, reason = False, ""
                if blocked:
                    return {
                        "messages": [
                            HumanMessage(
                                content=f"SubagentStop hook 阻断收工，请继续完成任务：{reason}",
                                name="subagent_stop_hook",
                            )
                        ],
                        "stop_reason": StopReason.CONTINUE,
                        "errors": [],
                        "retry_count": 0,
                    }

            logger.debug("observe_node: AI returned final text response, completing turn")
            if span:
                span.set_attribute("stop_reason", "task_complete")
            return {
                "stop_reason": StopReason.TASK_COMPLETE,
                "errors": [],
                "retry_count": 0,
            }

        # 5. 真正的空转 - 既无工具结果也无有效 AI 回复
        logger.debug("observe_node: no tool results and no AI reply, idle loop")
        if span:
            span.set_attribute("stop_reason", "idle_loop")
        return {"stop_reason": StopReason.IDLE_LOOP}
