"""交互式原地权限审批通道（对齐 Claude Code 的现场 y/a/n 弹窗审批）。

架构设计：
- 使用 `contextvars.ContextVar` 挂载异步审批回调，默认为 `None`：
  * 单元测试、无头 `ask` 模式、子代理环境下为 `None`，自动保持既有 `WAITING_CONFIRMATION` 契约；
  * 交互式 REPL 启动图循环前安装 `make_repl_approval_handler(prompt_session, display)`，
    遇到 `PermissionAskRequired` / `PathConfirmationRequired` / `McpConfirmationRequired` /
    `PlanApprovalRequired` 时现场暂停弹出 Rich 面板供用户按 `[y] 仅本次 / [a] 本会话 / [n] 拒绝`
    审批，允许则立即重试工具、拒绝则把原因回流给 LLM 继续自纠，全程不中断主循环。
"""

import contextvars
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional


@dataclass
class ApprovalRequest:
    kind: str  # "permission" | "path" | "mcp" | "plan"
    tool_name: str
    confirmation_key: str
    summary: str
    detail: str = ""


@dataclass
class ApprovalDecision:
    action: str  # "allow_once" | "allow_session" | "deny"
    reason: str = ""


ApprovalHandler = Callable[[ApprovalRequest], Awaitable[ApprovalDecision]]

_inline_approval_handler: contextvars.ContextVar[Optional[ApprovalHandler]] = (
    contextvars.ContextVar("inline_approval_handler", default=None)
)


def set_inline_approval_handler(handler: Optional[ApprovalHandler]) -> contextvars.Token:
    """安装当前协程上下文的原地审批处理器。"""
    return _inline_approval_handler.set(handler)


def reset_inline_approval_handler(token: contextvars.Token) -> None:
    """还原原地审批处理器。"""
    _inline_approval_handler.reset(token)


def get_inline_approval_handler() -> Optional[ApprovalHandler]:
    """读取当前协程上下文的原地审批处理器（子代理始终返回 None）。"""
    from ..tools.file_ops import is_subagent_mode

    if is_subagent_mode():
        return None
    return _inline_approval_handler.get()


def parse_approval_input(raw: str) -> ApprovalDecision:
    """解析用户的现场审批按键输入。"""
    text = (raw or "").strip()
    low = text.lower()
    if low in ("y", "yes", "1", "once", "允许", "同意"):
        return ApprovalDecision(action="allow_once")
    if low in ("a", "all", "always", "s", "session", "2", "始终", "会话"):
        return ApprovalDecision(action="allow_session")
    if low in ("n", "no", "3", "拒绝", "取消", ""):
        return ApprovalDecision(action="deny", reason="")
    # 支持 "n 不要改这个文件" 或直接输入拒绝理由
    if low.startswith(("n ", "no ")):
        return ApprovalDecision(action="deny", reason=text.split(None, 1)[1].strip())
    return ApprovalDecision(action="deny", reason=text)


def make_repl_approval_handler(prompt_session, display) -> ApprovalHandler:
    """构造面向 REPL 终端的 Rich 交互式审批处理器。"""
    from rich.markup import escape
    from rich.panel import Panel

    async def _handler(req: ApprovalRequest) -> ApprovalDecision:
        kind_label = {
            "permission": "权限确认",
            "path": "工作区外路径确认",
            "mcp": "MCP 工具确认",
            "plan": "计划审批",
        }.get(req.kind, "操作确认")

        body_lines = [f"[bold]{escape(req.summary)}[/]"]
        if req.detail:
            detail_trim = req.detail.strip()
            if len(detail_trim) > 2200:
                detail_trim = detail_trim[:2200] + "\n…（已截断）"
            body_lines.append("")
            body_lines.append(escape(detail_trim))

        display.console.print()
        display.console.print(
            Panel(
                "\n".join(body_lines),
                title=f"[bold yellow]⚠ {kind_label} · {escape(req.tool_name)}[/]",
                border_style="yellow",
                padding=(0, 1),
            )
        )

        if req.kind == "plan":
            prompt_text = "批准此计划并切入执行模式？[y=批准 / n=拒绝并输入修改意见]: "
        else:
            prompt_text = "选择操作 [y=仅本次允许 / a=本会话同类放行 / n=拒绝(可附原因)]: "

        from .interrupt import pause_escape_monitor

        try:
            with pause_escape_monitor():
                if prompt_session is not None and hasattr(prompt_session, "prompt_async"):
                    answer = await prompt_session.prompt_async(prompt_text)
                else:
                    answer = input(prompt_text)
        except (KeyboardInterrupt, EOFError):
            return ApprovalDecision(action="deny", reason="用户取消了确认")

        decision = parse_approval_input(answer)
        if decision.action == "allow_once":
            display.console.print("[green]✓ 已允许本次执行[/]")
        elif decision.action == "allow_session":
            display.console.print("[green]✓ 已在本会话放行同类操作[/]")
        else:
            note = f"（{escape(decision.reason)}）" if decision.reason else ""
            display.console.print(f"[yellow]✗ 已拒绝执行{note}[/]")
        return decision

    return _handler
