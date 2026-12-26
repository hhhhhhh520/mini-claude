"""Tools module - exports all tools and provides helper functions."""

from typing import Dict, Any, List, Optional

from .base import BaseTool, ToolRegistry, tool_registry, register_tool
from .file_ops import (
    ReadFileTool,
    WriteFileTool,
    EditFileTool,
    ListDirTool,
    SearchFilesTool,
    SearchContentTool,
    set_current_agent,
    set_subagent_mode,
    is_subagent_mode,
    get_current_agent,
)
from .bash import RunCommandTool, RunBackgroundTool, TaskOutputTool, TaskKillTool
from .agent_spawn import (
    SpawnAgentTool,
    ListAgentsTool,
    GetResultTool,
    SpawnParallelTool,
)
from .web_search import WebSearchTool
from .web_fetch import WebFetchTool
from .weather import WeatherTool
from .todos import TodoWriteTool, validate_todos
from .memory_tool import MemorySaveTool
from .plan_mode import ExitPlanModeTool
from .repo_map_tool import RepoMapTool
from .tasks import (
    TaskCreateTool,
    TaskUpdateTool,
    TaskListTool,
    TaskGetTool,
    apply_task_create,
    apply_task_update,
    apply_task_list,
    apply_task_get,
    get_session_tasks,
    set_session_tasks,
    reset_session_tasks,
)
from .parallel import (
    PlanParallelTool,
    ExecuteParallelTool,
    ParallelStatusTool,
    AggregateResultsTool,
)
from .health_check import (
    ToolHealthChecker,
    ToolHealthStatus,
    ToolHealthResult,
    ToolHealthSummary,
    get_tool_health_checker,
    check_tool_health,
    check_all_tools_health,
)
from .cache import (
    ToolCache,
    CacheEntry,
    CacheStats,
    get_tool_cache,
    reset_tool_cache,
)
from .dependencies import (
    ToolDependency,
    DependencyGraph,
    DependencyType,
    CyclicDependencyError,
    get_dependency_graph,
    reset_dependency_graph,
)


# 默认对主 Agent LLM 暴露的 15 个高信噪比核心编程工具（参考 Claude Code / pi 工具精简原则）：
# 剔除非编程工具（weather）、底层锁调试（list_locks / force_write）及重叠的多套并行/任务工具，
# 大幅降低每轮 Schema Token 开销与小模型选错工具的概率。
# 全部工具仍注册在 ToolRegistry 中（execute_tool / 子代理白名单 / EXPOSE_ALL_TOOLS=true 完整可用）。
CORE_LLM_TOOLS = frozenset(
    {
        "read_file",
        "write_file",
        "edit_file",
        "list_dir",
        "search_files",
        "search_content",
        "repo_map",
        "run_command",
        "run_background",
        "task_output",
        "task_kill",
        "web_search",
        "web_fetch",
        "todo_write",
        "memory_save",
        "exit_plan_mode",
        "spawn_agent",
        "get_result",
    }
)

TASK_V2_TOOLS = frozenset({"task_create", "task_update", "task_list", "task_get"})


def get_all_tools() -> List[Dict[str, Any]]:
    """Get all registered tool definitions."""
    return tool_registry.get_all_definitions()


def get_llm_tools(
    expose_all: Optional[bool] = None,
    include_tasks: bool = False,
) -> List[Dict[str, Any]]:
    """获取默认发送给主 Agent LLM 的精简核心工具定义列表（含动态 MCP 工具）。"""
    all_defs = tool_registry.get_all_definitions()
    if expose_all is None:
        from mini_claude.config.settings import settings

        expose_all = bool(getattr(settings, "expose_all_tools", False))
    if expose_all:
        return all_defs

    allowed = set(CORE_LLM_TOOLS)
    if include_tasks:
        allowed |= TASK_V2_TOOLS

    return [
        t for t in all_defs if t.get("name") in allowed or str(t.get("name", "")).startswith("mcp_")
    ]


def get_tool(name: str) -> BaseTool:
    """Get a tool by name."""
    return tool_registry.get(name)


async def execute_tool(name: str, params: Dict[str, Any]) -> str:
    """Execute a tool by name with given parameters."""
    return await tool_registry.execute(name, params)


def list_tools() -> List[str]:
    """List all registered tool names."""
    return tool_registry.list_tools()


__all__ = [
    # Base classes
    "BaseTool",
    "ToolRegistry",
    "tool_registry",
    "register_tool",
    # File tools
    "ReadFileTool",
    "WriteFileTool",
    "EditFileTool",
    "ListDirTool",
    "SearchFilesTool",
    "SearchContentTool",
    # Agent context functions
    "set_current_agent",
    "get_current_agent",
    "set_subagent_mode",
    "is_subagent_mode",
    # Bash tools
    "RunCommandTool",
    "RunBackgroundTool",
    "TaskOutputTool",
    "TaskKillTool",
    # Agent tools
    "SpawnAgentTool",
    "ListAgentsTool",
    "GetResultTool",
    "SpawnParallelTool",
    # Parallel execution tools
    "PlanParallelTool",
    "ExecuteParallelTool",
    "ParallelStatusTool",
    "AggregateResultsTool",
    # Web tools
    "WebSearchTool",
    "WebFetchTool",
    "WeatherTool",
    # Todos & Memory
    "TodoWriteTool",
    "validate_todos",
    "MemorySaveTool",
    # Plan mode & Repo map
    "ExitPlanModeTool",
    "RepoMapTool",
    # Tasks (v2)
    "TaskCreateTool",
    "TaskUpdateTool",
    "TaskListTool",
    "TaskGetTool",
    "apply_task_create",
    "apply_task_update",
    "apply_task_list",
    "apply_task_get",
    "get_session_tasks",
    "set_session_tasks",
    "reset_session_tasks",
    # Health check
    "ToolHealthChecker",
    "ToolHealthStatus",
    "ToolHealthResult",
    "ToolHealthSummary",
    "get_tool_health_checker",
    "check_tool_health",
    "check_all_tools_health",
    # Cache
    "ToolCache",
    "CacheEntry",
    "CacheStats",
    "get_tool_cache",
    "reset_tool_cache",
    # Dependencies
    "ToolDependency",
    "DependencyGraph",
    "DependencyType",
    "CyclicDependencyError",
    "get_dependency_graph",
    "reset_dependency_graph",
    # Helper functions
    "CORE_LLM_TOOLS",
    "get_all_tools",
    "get_llm_tools",
    "get_tool",
    "execute_tool",
    "list_tools",
]
