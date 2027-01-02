"""Router functions for agent graph - 路由函数模块."""

from .state import AgentState, StopReason
from ..utils.logger import get_logger

logger = get_logger("mini_claude.agent.routers")


def route_after_observe(state: AgentState) -> str:
    """Observe 节点后的路由

    Returns:
        "continue": 本轮有工具调用，继续下一轮 THINK → ACT
        "error": 发生系统/LLM 级错误，进入错误处理
        "complete": LLM 已给出最终回复 / 等待确认 / 达到上限 / 空转，结束本回合
    """
    stop_reason = state.get("stop_reason", StopReason.CONTINUE)

    logger.debug("route_after_observe", stop_reason=str(stop_reason))

    if stop_reason == StopReason.ERROR:
        return "error"
    elif stop_reason in (
        StopReason.IDLE_LOOP,
        StopReason.TASK_COMPLETE,
        StopReason.MAX_ITERATIONS,
        StopReason.WAITING_CONFIRMATION,
    ):
        return "complete"
    return "continue"


def route_on_error(state: AgentState) -> str:
    """错误处理后的路由

    Returns:
        "retry": 重试执行
        "abort": 超过重试上限，终止
    """
    retry_count = state.get("retry_count", 0)

    logger.debug("route_on_error", retry_count=retry_count)

    if retry_count >= 3:
        return "abort"
    else:
        return "retry"
