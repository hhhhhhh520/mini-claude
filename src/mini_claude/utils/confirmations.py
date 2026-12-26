"""确认键统一路由（P3）与单次临时放行上下文管理器。

pending_confirmation_path 现在有四种形态：
- 普通路径                    → approve_path（原有逻辑）
- mcp:<server>:<tool>        → MCP 工具会话放行（P2）
- perm:<tool>:<arg>          → 权限 ask 会话放行（P3）
- plan                       → plan 模式审批通过（收敛批次③C）：切到
  accept_edits 模式，模型随即开始执行已批准的计划

REPL 的 'yes' 分支与原地审批流（cli/approval.py）共用这里的路由函数。
"""

from contextlib import contextmanager
import os
from typing import Iterator


def route_confirmation_key(key: str) -> bool:
    """处理以约定前缀开头的确认键；返回 True 表示已处理（勿再走 approve_path）。"""
    if key.startswith("mcp:"):
        from ..mcp.manager import approve_confirmation_key

        return approve_confirmation_key(key)
    if key.startswith("perm:"):
        rest = key[len("perm:") :]
        if ":" in rest:
            tool, arg = rest.split(":", 1)
        else:
            tool, arg = rest, ""
        from ..permissions.manager import get_permission_manager

        get_permission_manager().approve_session(tool, arg)
        return True
    if key == "plan":
        from ..permissions.manager import get_permission_manager
        from ..permissions.mode import PermissionMode

        get_permission_manager().set_mode(PermissionMode.ACCEPT_EDITS)
        return True
    return False


def approve_confirmation_permanently(key: str) -> None:
    """会话级放行任意形态的确认键（mcp:/perm:/plan/普通路径）。"""
    if not route_confirmation_key(key):
        from .safety import approve_path

        approve_path(key)


@contextmanager
def temporary_approval_scope(key: str) -> Iterator[None]:
    """仅对单次工具调用临时放行，结束后自动撤销（若此前尚未会话放行）。

    注：`plan` 审批通过语义本身是切出 plan 模式开始执行，不做回撤。
    """
    if key == "plan":
        route_confirmation_key(key)
        yield
        return

    if key.startswith("perm:"):
        rest = key[len("perm:") :]
        tool, arg = rest.split(":", 1) if ":" in rest else (rest, "")
        from ..permissions.manager import _ask_key, get_permission_manager

        pm = get_permission_manager()
        ask_k = _ask_key(tool, arg)
        already = ask_k in pm._session_approved
        pm._session_approved.add(ask_k)
        try:
            yield
        finally:
            if not already:
                pm._session_approved.discard(ask_k)
        return

    if key.startswith("mcp:"):
        rest = key[len("mcp:") :]
        if ":" in rest:
            server, tool = rest.split(":", 1)
            from ..mcp.manager import _approve_key, get_mcp_manager

            mgr = get_mcp_manager()
            mcp_k = _approve_key(server, tool)
            already = mcp_k in mgr._approved
            mgr._approved.add(mcp_k)
            try:
                yield
            finally:
                if not already:
                    mgr._approved.discard(mcp_k)
            return
        yield
        return

    # 普通路径
    from . import safety

    path_abs = os.path.abspath(key)
    already = path_abs in safety._approved_paths
    safety._approved_paths.add(path_abs)
    try:
        yield
    finally:
        if not already:
            safety._approved_paths.discard(path_abs)
