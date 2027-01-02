"""Base tool definitions."""

from abc import ABC, abstractmethod
from typing import Dict, Any, List, Optional, Callable
from dataclasses import dataclass
import time


@dataclass
class ToolDefinition:
    """Definition of a tool."""

    name: str
    description: str
    parameters: Dict[str, Any]
    handler: Callable


class BaseTool(ABC):
    """Base class for all tools."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Tool name."""
        pass

    @property
    @abstractmethod
    def description(self) -> str:
        """Tool description."""
        pass

    @property
    @abstractmethod
    def parameters(self) -> Dict[str, Any]:
        """JSON Schema for parameters."""
        pass

    @abstractmethod
    async def execute(self, **kwargs) -> str:
        """Execute the tool."""
        pass

    @property
    def examples(self) -> List[Dict[str, Any]]:
        """Few-shot examples for tool usage."""
        return []

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary format for LLM."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "examples": self.examples,
        }


class ToolRegistry:
    """Registry for all available tools."""

    def __init__(self):
        self._tools: Dict[str, BaseTool] = {}

    def register(self, tool: BaseTool):
        """Register a tool."""
        self._tools[tool.name] = tool

    def unregister(self, name: str) -> bool:
        """Unregister a tool."""
        if name in self._tools:
            del self._tools[name]
            return True
        return False

    def get(self, name: str) -> Optional[BaseTool]:
        """Get a tool by name."""
        return self._tools.get(name)

    def list_tools(self) -> List[str]:
        """List all registered tool names."""
        return list(self._tools.keys())

    def get_all_definitions(self) -> List[Dict[str, Any]]:
        """Get all tool definitions."""
        return [tool.to_dict() for tool in self._tools.values()]

    async def execute(self, name: str, params: Dict[str, Any]) -> str:
        """Execute a tool by name with audit logging, caching, hooks, permissions, and degradation.

        P3 单一裁决点：PreToolUse hook（可 deny/allow/ask/updatedInput）
        → 权限门（deny/ask；hook allow 跳过 ask）→ 工具降级检查 → 缓存/执行 → PostToolUse hook。
        子代理跳过双门（子代理有自己的工具白名单体系，且不在子代理中执行用户 hook）。
        """
        from ..utils.logger import get_logger, get_audit_logger
        from ..config.settings import settings
        from ..agent.nodes._shared import get_degradation_manager

        logger = get_logger("mini_claude.tools.registry")
        audit = get_audit_logger()

        from .file_ops import is_subagent_mode

        subagent = is_subagent_mode()

        # --- PreToolUse hook ---
        hook_allow = False
        if not subagent:
            hooks = _gate_hook_dispatcher()
            if hooks is not None:
                verdict = await hooks.dispatch_pre_tool_use(name, params)
                if verdict.blocked:
                    logger.info("tool blocked by PreToolUse hook", tool_name=name)
                    return f"Error: 被 PreToolUse hook 阻断：{verdict.blocked}"
                if verdict.updated_input is not None:
                    logger.info("tool input rewritten by PreToolUse hook", tool_name=name)
                    params = verdict.updated_input
                hook_allow = verdict.allow
                if verdict.force_ask:
                    from ..permissions.manager import PermissionAskRequired
                    from ..permissions.rules import primary_arg

                    logger.info("tool forced to ask by PreToolUse hook", tool_name=name)
                    raise PermissionAskRequired(name, primary_arg(name, params))

        # --- 权限门 ---
        if not subagent and not hook_allow:
            perm = _gate_permission_manager()
            if perm is not None:
                decision = perm.decide(name, params)
                if decision.action == "deny":
                    logger.info("tool denied by permission", tool_name=name, reason=decision.reason)
                    return f"Error: 权限拒绝（{decision.reason}）。如需执行请让用户调整权限规则或退出 plan 模式。"
                if decision.action == "ask":
                    from ..permissions.manager import PermissionAskRequired
                    from ..permissions.rules import primary_arg

                    raise PermissionAskRequired(name, primary_arg(name, params))

        # Degradation check: skip tool if it has too many recent failures
        degr_manager = get_degradation_manager()
        if degr_manager.tool.should_skip(name):
            replacement = degr_manager.tool.get_replacement(name)
            if replacement:
                return f"Error: Tool '{name}' is temporarily disabled. Try '{replacement}' instead."
            return f"Error: Tool '{name}' is temporarily disabled due to repeated failures."

        tool = self.get(name)
        if not tool:
            raise ValueError(f"Unknown tool: {name}")

        # Check cache first if enabled
        if settings.tool_cache_enabled:
            from .cache import get_tool_cache

            cache = get_tool_cache()
            cached_result, hit = cache.get(name, params)
            if hit:
                logger.debug("Tool cache hit", tool_name=name)
                return cached_result

        start_time = time.time()

        try:
            result = await tool.execute(**params)
            duration_ms = (time.time() - start_time) * 1000

            degr_manager.tool.record_success(name)

            # Cache successful result if cacheable; invalidate stale file/search cache after writes
            if settings.tool_cache_enabled and not result.startswith("Error"):
                from .cache import get_tool_cache

                cache = get_tool_cache()
                if name in (
                    "write_file",
                    "edit_file",
                    "force_write",
                    "run_command",
                    "memory_save",
                ):
                    cache.invalidate()
                else:
                    cache.set(name, params, result)

            if audit:
                audit.log_tool_call(
                    tool_name=name,
                    arguments=params,
                    result=result,
                    success=True,
                    duration_ms=duration_ms,
                )

            # --- PostToolUse hook ---
            if not subagent:
                hooks = _gate_hook_dispatcher()
                if hooks is not None:
                    replacement = await hooks.dispatch_post_tool_use(name, params, result)
                    if replacement is not None:
                        logger.info("tool output replaced by PostToolUse hook", tool_name=name)
                        result = replacement

            logger.debug("Tool executed", tool_name=name, duration_ms=round(duration_ms, 2))
            return result

        except Exception as e:
            duration_ms = (time.time() - start_time) * 1000

            degr_manager.tool.record_failure(name, str(e))

            if audit:
                audit.log_tool_call(
                    tool_name=name,
                    arguments=params,
                    result=str(e),
                    success=False,
                    duration_ms=duration_ms,
                )

            logger.error("Tool execution failed", tool_name=name, error=str(e))
            raise


# Global tool registry
tool_registry = ToolRegistry()


def register_tool(tool: BaseTool):
    """Decorator/function to register a tool."""
    tool_registry.register(tool)
    return tool


def _gate_permission_manager():
    """延迟解析权限管理器（函数内 import 避免循环依赖，便于测试注入）。"""
    from ..permissions.manager import get_permission_manager

    return get_permission_manager()


def _gate_hook_dispatcher():
    """延迟解析 hook 分发器。"""
    from ..hooks.dispatcher import get_hook_dispatcher

    return get_hook_dispatcher()
