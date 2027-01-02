"""Think node: Check iteration limits and reset per-turn error state."""

from ._shared import (
    AgentState,
    StopReason,
    AIMessage,
    get_max_iterations,
    logger,
)


async def think_node(state: AgentState) -> dict:
    """Think 节点：检查迭代限制并在首轮重置错误状态。

    注意：系统提示与 skills 不在这里写入 messages（add reducer 会导致重复），
    而是由 act 节点在每次 LLM 调用时通过 build_system_messages 前置。
    """
    iteration = state["iteration"]

    max_iter = get_max_iterations(state)
    if iteration >= max_iter:
        logger.debug("think_node: max iterations reached", iteration=iteration, max_iter=max_iter)
        return {
            "stop_reason": StopReason.MAX_ITERATIONS,
            "messages": [AIMessage(content="达到最大迭代次数，任务终止。")],
        }

    if iteration == 0:
        logger.debug("think_node: iteration 0, resetting error state")
        return {
            "messages": [],
            "iteration": 1,
            "stop_reason": StopReason.CONTINUE,
            "errors": [],
            "retry_count": 0,
        }

    logger.debug("think_node: iteration", iteration=iteration + 1, max_iter=max_iter)
    return {
        "iteration": iteration + 1,
        "stop_reason": StopReason.CONTINUE,
    }
