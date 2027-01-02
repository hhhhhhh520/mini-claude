"""Agent graph nodes module.

This module contains the 5 active node functions for the LangGraph agent:
    think_node: Check iteration limits and reset per-turn error counters
    act_node: Call LLM and execute tools
    observe_node: Observe results and decide next steps
    handle_error_node: Check retry count and format system/LLM error guidance
    retry_node: Prepare for re-execution
"""

from .exceptions import (
    ToolExecutionError,
    ToolTimeoutError,
    ToolParameterError,
)

from .think import think_node
from .act import act_node
from .observe import observe_node
from .error_handling import handle_error_node
from .retry import retry_node


def __getattr__(name: str):
    """llm_provider 懒加载兼容面（PEP 562）。"""
    if name == "llm_provider":
        from ._shared import get_llm_provider

        return get_llm_provider()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "think_node",
    "act_node",
    "observe_node",
    "handle_error_node",
    "retry_node",
    "ToolExecutionError",
    "ToolTimeoutError",
    "ToolParameterError",
    "llm_provider",
]
