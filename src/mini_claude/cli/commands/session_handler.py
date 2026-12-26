"""Session command handler for session management.

Commands:
    /save [id] - Save current session
    /load <id> - Load a saved session
    /resume <id> - Resume a saved thread (with checkpoint recovery)
    /sessions - List saved sessions
    /interrupted - List interrupted sessions available for recovery
"""

from typing import Optional
import uuid

from rich.table import Table

from .base import CommandHandler, CommandContext, CommandResult
from ...utils.session import get_session_manager
from ...utils.token_manager import count_messages_tokens


def _dict_messages_to_langchain(messages: list, summary: Optional[str] = None) -> list:
    """将 SessionManager 保存的 dict 消息列表转换为 LangChain 消息以播种进 checkpointer."""
    from langchain_core.messages import AIMessage, HumanMessage

    out = []
    if summary and summary.strip():
        out.append(AIMessage(content=f"[历史对话摘要]\n{summary.strip()}"))
    for item in messages or []:
        if not isinstance(item, dict):
            continue
        role = item.get("role", "user")
        content = str(item.get("content", "") or "")
        if role == "assistant":
            out.append(AIMessage(content=content))
        else:
            out.append(HumanMessage(content=content))
    return out


async def _seed_thread_in_checkpointer(
    thread_id: str, messages: list, summary: Optional[str] = None
) -> bool:
    """把加载出的会话消息真正写入 LangGraph SQLite checkpointer，使后续对话可见历史."""
    try:
        from ...agent.graph import get_agent_graph

        lc_msgs = _dict_messages_to_langchain(messages, summary=summary)
        if not lc_msgs:
            return False
        graph = get_agent_graph()
        await graph.aupdate_state(
            {"configurable": {"thread_id": thread_id}},
            {"messages": lc_msgs},
        )
        return True
    except Exception:
        return False


class SessionCommandHandler(CommandHandler):
    """Handle session management commands."""

    commands = [
        "/save",
        "/load",
        "/resume",
        "/sessions",
        "/interrupted",
        "/reset",
        "/thread",
    ]

    async def handle(self, ctx: CommandContext) -> CommandResult:
        """Handle session commands."""
        cmd = ctx.command
        args = ctx.args.strip()

        if cmd == "/save":
            return self._save_session(ctx, args or "default")

        if cmd == "/load":
            if not args:
                return CommandResult(
                    handled=True,
                    message="[red]Usage: /load <session_id>[/]",
                )
            return await self._load_session(ctx, args)

        if cmd == "/resume":
            if not args:
                return CommandResult(
                    handled=True,
                    message="[red]Usage: /resume <thread_id>[/]",
                )
            return await self._resume_session(ctx, args)

        if cmd == "/sessions":
            return self._list_sessions(ctx)

        if cmd == "/interrupted":
            return self._list_interrupted(ctx)

        if cmd == "/reset":
            return self._reset_session(ctx)

        if cmd == "/thread":
            if not args:
                return CommandResult(
                    handled=True,
                    message="[red]Usage: /thread <id>[/]",
                )
            return self._switch_thread(ctx, args)

        return CommandResult(handled=False)

    def _save_session(self, ctx: CommandContext, session_id: str) -> CommandResult:
        """Save current session."""
        manager = get_session_manager()
        token_count = count_messages_tokens(ctx.messages)
        manager.save_session(
            session_id,
            ctx.messages,
            summary=ctx.session.summary,
            token_count=token_count,
        )
        return CommandResult(
            handled=True,
            message=f"[dim]Session saved as: {session_id}[/]",
        )

    async def _load_session(self, ctx: CommandContext, session_id: str) -> CommandResult:
        """Load a saved session and seed it into a new LangGraph checkpointer thread."""
        manager = get_session_manager()
        loaded, summary = manager.load_session(session_id)

        if loaded:
            new_tid = f"loaded_{session_id}_{uuid.uuid4().hex[:8]}"
            ctx.messages = loaded
            ctx.session.summary = summary
            ctx.session._rewind_configurable = None
            ctx.thread_id = new_tid
            await _seed_thread_in_checkpointer(new_tid, loaded, summary=summary)
            return CommandResult(
                handled=True,
                message=f"[dim]Session loaded: {session_id} ({len(loaded)} messages, thread={new_tid})[/]",
            )

        return CommandResult(
            handled=True,
            message=f"[dim]Session not found: {session_id}[/]",
        )

    async def _resume_session(self, ctx: CommandContext, thread_id: str) -> CommandResult:
        """Resume session with checkpoint recovery (supports both checkpointer threads and /save sessions)."""
        from langchain_core.messages import AIMessage, HumanMessage

        manager = get_session_manager()

        # Check for execution state (checkpoint recovery)
        exec_state = manager.load_execution_state(thread_id)
        if exec_state:
            ctx.display.console.print(f"[yellow]Found interrupted session: {thread_id}[/]")
            ctx.display.console.print(f"[dim]  Current node: {exec_state.current_node}[/]")
            ctx.display.console.print(f"[dim]  Iterations: {exec_state.iteration_count}[/]")
            if exec_state.last_error:
                ctx.display.console.print(f"[dim]  Last error: {exec_state.last_error[:50]}...[/]")
            ctx.display.console.print("[dim]Resuming from checkpoint...[/]")

            loaded, summary = manager.load_session(thread_id)
            if loaded:
                ctx.messages = loaded
                ctx.session.summary = summary

            ctx.thread_id = thread_id
            ctx.session._rewind_configurable = None
            ctx.session._execution_state = exec_state

            return CommandResult(
                handled=True,
                message=f"[green]Session resumed from checkpoint: {thread_id}[/]",
            )

        # 优先检查 LangGraph SQLite checkpointer 中是否已有该 thread_id 的真实快照
        ckpt_msgs = []
        try:
            from ...agent.graph import get_agent_graph

            snap = await get_agent_graph().aget_state({"configurable": {"thread_id": thread_id}})
            ckpt_msgs = list((snap.values or {}).get("messages") or [])
        except Exception:
            ckpt_msgs = []

        # Fallback: regular message resume from SessionManager
        loaded, summary = manager.load_session(thread_id)
        if ckpt_msgs and not loaded:
            ctx.messages = [
                {
                    "role": "assistant" if isinstance(m, AIMessage) else "user",
                    "content": str(getattr(m, "content", "") or ""),
                }
                for m in ckpt_msgs
                if isinstance(m, (HumanMessage, AIMessage))
            ]
            ctx.thread_id = thread_id
            ctx.session._rewind_configurable = None
            return CommandResult(
                handled=True,
                message=f"[dim]Resumed thread from checkpoint: {thread_id} ({len(ctx.messages)} messages)[/]",
            )

        if loaded:
            ctx.messages = loaded
            ctx.thread_id = thread_id
            ctx.session.summary = summary
            ctx.session._rewind_configurable = None
            if not ckpt_msgs:
                await _seed_thread_in_checkpointer(thread_id, loaded, summary=summary)

            msg = f"[dim]Resumed thread: {thread_id} ({len(loaded)} messages)[/]"
            if summary:
                msg += f"\n[dim]Summary: {summary[:100]}...[/]"
            return CommandResult(handled=True, message=msg)

        return CommandResult(
            handled=True,
            message=f"[dim]Thread not found: {thread_id}[/]",
        )

    def _list_sessions(self, ctx: CommandContext) -> CommandResult:
        """List saved sessions."""
        manager = get_session_manager()
        sessions = manager.list_sessions()

        if sessions:
            ctx.display.console.print("[bold]Saved sessions:[/]")
            for s in sessions:
                ctx.display.console.print(f"  {s['id']}: {s['message_count']} messages")
        else:
            ctx.display.console.print("[dim]No saved sessions.[/]")

        return CommandResult(handled=True)

    def _list_interrupted(self, ctx: CommandContext) -> CommandResult:
        """List interrupted sessions for checkpoint recovery."""
        manager = get_session_manager()
        interrupted = manager.list_interrupted_sessions()

        if interrupted:
            table = Table(title="Interrupted Sessions (Available for Recovery)")
            table.add_column("Session ID", style="cyan")
            table.add_column("Node", style="yellow")
            table.add_column("Iterations", style="white")
            table.add_column("Has Error", style="red")
            table.add_column("Updated", style="dim")

            for s in interrupted:
                table.add_row(
                    s["id"],
                    s["current_node"],
                    str(s["iteration_count"]),
                    "Yes" if s["has_error"] else "No",
                    s["updated_at"][:16] if s["updated_at"] else "N/A",
                )

            ctx.display.console.print(table)
            ctx.display.console.print("\n[dim]Use /resume <id> to recover a session[/]")
        else:
            ctx.display.console.print("[dim]No interrupted sessions found.[/]")

        return CommandResult(handled=True)

    def _reset_session(self, ctx: CommandContext) -> CommandResult:
        """Reset session history and switch to a fresh checkpointer thread."""
        from ...utils.file_tracker import reset_file_tracker

        ctx.messages = []
        ctx.session.summary = None
        ctx.session._rewind_configurable = None
        ctx.thread_id = f"thread_{uuid.uuid4().hex[:10]}"
        reset_file_tracker()
        return CommandResult(
            handled=True,
            message="[dim]Conversation history cleared.[/]",
        )

    def _switch_thread(self, ctx: CommandContext, thread_id: str) -> CommandResult:
        """Switch to a different thread."""
        ctx.thread_id = thread_id
        ctx.messages = []
        ctx.session._rewind_configurable = None
        return CommandResult(
            handled=True,
            message=f"[dim]Switched to thread: {thread_id}[/]",
        )

    def get_help_text(self) -> str:
        """Get help text for session commands."""
        return (
            "/reset - Clear conversation history\n"
            "/thread <id> - Switch to a new thread\n"
            "/resume <id> - Resume a saved thread (with checkpoint recovery)\n"
            "/interrupted - List interrupted sessions available for recovery\n"
            "/save [id] - Save current session\n"
            "/load <id> - Load a saved session\n"
            "/sessions - List saved sessions"
        )
