"""Rich output formatting for CLI."""

import sys
import io
from typing import Dict, List
from enum import Enum

from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.markdown import Markdown
from rich.syntax import Syntax
from rich.table import Table


class AgentStatus(Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class SuggestionDisplay:
    """Display suggestions using Rich panels."""

    def __init__(self, console: Console):
        self.console = console

    def show_suggestion(self, suggestion) -> None:
        """Display a single suggestion with Rich Panel.

        Args:
            suggestion: Suggestion object from suggestion module
        """
        # Import here to avoid circular dependency
        from ..agent.suggestion import Priority

        # Determine color based on priority
        color_map = {
            Priority.HIGH: "red",
            Priority.MEDIUM: "yellow",
            Priority.LOW: "blue",
        }
        color = color_map.get(suggestion.priority, "white")

        # Build content
        lines = [suggestion.description, ""]

        if suggestion.actions:
            lines.append("[bold]Suggested Actions:[/]")
            for i, action in enumerate(suggestion.actions, 1):
                lines.append(f"  {i}. {action}")
            lines.append("")

        if suggestion.command:
            lines.append(f"[bold]Quick Command:[/] [cyan]{suggestion.command}[/]")

        if suggestion.doc_link:
            lines.append(
                f"[bold]Documentation:[/] [link={suggestion.doc_link}]{suggestion.doc_link}[/]"
            )

        content = "\n".join(lines)

        # Create panel with priority-based styling
        self.console.print(
            Panel(
                content,
                title=f"[bold {color}]💡 {suggestion.title}[/]",
                border_style=color,
                padding=(1, 2),
            )
        )

    def show_suggestions(self, suggestions: List, title: str = "Suggestions") -> None:
        """Display multiple suggestions.

        Args:
            suggestions: List of Suggestion objects
            title: Panel title
        """
        if not suggestions:
            return

        self.console.print(f"\n[bold]{title}:[/]")
        for suggestion in suggestions:
            self.show_suggestion(suggestion)


_WINDOWS_UTF8_CONFIGURED = False


def _ensure_windows_utf8_stdio() -> None:
    """安全配置 Windows 终端 UTF-8 输出（使用 reconfigure 原地切换，避免重复包裹 TextIOWrapper 导致 GC 关闭底层 buffer）。"""
    global _WINDOWS_UTF8_CONFIGURED
    if _WINDOWS_UTF8_CONFIGURED or sys.platform != "win32" or "pytest" in sys.modules:
        return
    _WINDOWS_UTF8_CONFIGURED = True
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        if stream is None:
            continue
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
                continue
            except Exception:
                pass
        buf = getattr(stream, "buffer", None)
        if buf is not None and not getattr(buf, "closed", False):
            try:
                setattr(
                    sys,
                    stream_name,
                    io.TextIOWrapper(buf, encoding="utf-8", errors="replace"),
                )
            except Exception:
                pass


class AgentDisplay:
    """Rich-based display for agent interactions."""

    def __init__(self):
        _ensure_windows_utf8_stdio()
        self.console = Console()
        self._streaming_text = ""
        self._last_streamed_text = ""
        self._is_streaming = False
        self._is_streaming_tool = False
        self._is_streaming_reasoning = False
        self._tool_args_chars = 0
        self._tool_args_truncated = False
        self._streamed = False  # Whether streaming text output was used in current turn
        self._quiet = False  # True in --json / programmatic mode to suppress visual panels
        self._suggestion_display = SuggestionDisplay(self.console)

    def welcome(self):
        """Display welcome message."""
        self.console.print(
            Panel.fit(
                "[bold blue]Mini Claude Code[/]\n"
                "[dim]A multi-agent CLI assistant[/]\n\n"
                "[dim]Type your request or /help for commands[/]",
                border_style="blue",
            )
        )

    def user_message(self, message: str):
        """Display user message."""
        # ISSUE-020：外部输入必须 escape，否则 prompt 里的 [red] 之类会被 rich
        # 当作 markup 解析，造成终端输出伪造。
        self.console.print(f"\n[bold green]You:[/] {escape(message)}")

    def agent_message(self, message: str):
        """Display agent response."""
        self.console.print("\n[bold blue]Assistant:[/]")
        # Try to render as markdown if it looks like markdown
        if any(marker in message for marker in ["```", "##", "**", "- "]):
            self.console.print(Markdown(message))
        else:
            self.console.print(escape(message))

    def start_stream(self):
        """Start streaming output."""
        if self._quiet:
            return
        if self._is_streaming_reasoning:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._is_streaming_reasoning = False
        self._streaming_text = ""
        self._last_streamed_text = ""
        self._is_streaming = True
        self._is_streaming_tool = False
        self._streamed = True
        self.console.print("\n[bold blue]Assistant:[/] ", end="")

    def stream_reasoning(self, token: str):
        """Stream model thinking/reasoning tokens in muted style."""
        if self._quiet or not token:
            return
        if not self._is_streaming_reasoning:
            self._is_streaming_reasoning = True
            self.console.print("\n[dim italic][Thinking] ", end="")
        self.console.print(f"[dim italic]{escape(token)}[/]", end="", highlight=False)

    def stream_token(self, token: str):
        """Stream a single token."""
        if self._quiet:
            return
        if self._is_streaming_reasoning:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._is_streaming_reasoning = False
        if not self._is_streaming or self._is_streaming_tool:
            if self._is_streaming_tool:
                sys.stdout.write(")\n")
                sys.stdout.flush()
                self._is_streaming_tool = False
            self.start_stream()
        self._streaming_text += token
        self._last_streamed_text = self._streaming_text
        # Print token directly (no formatting during stream)
        print(token, end="", flush=True)

    def end_stream(self):
        """End streaming output."""
        if self._quiet:
            self._is_streaming = False
            self._is_streaming_tool = False
            self._is_streaming_reasoning = False
            return
        if self._is_streaming_reasoning:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._is_streaming_reasoning = False
        if self._is_streaming_tool:
            sys.stdout.write(")\n")
            sys.stdout.flush()
            self._is_streaming_tool = False
            self._is_streaming = False
            self._tool_args_chars = 0
            self._tool_args_truncated = False
        elif self._is_streaming:
            print()  # New line after streaming
            self._is_streaming = False
            # Don't re-render - content was already printed during streaming
            # This avoids duplicate output

    def show_tool_call_start(self, tool_name: str):
        """Display tool call start (for streaming)."""
        if self._quiet:
            return
        if self._is_streaming_reasoning:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._is_streaming_reasoning = False
        if self._is_streaming_tool:
            sys.stdout.write(")")
        elif self._is_streaming:
            print()
        self._streaming_text = ""
        self._is_streaming = True
        self._is_streaming_tool = True
        self._tool_args_chars = 0
        self._tool_args_truncated = False
        self._current_tool = tool_name
        # Use sys.stdout for immediate output on Windows
        sys.stdout.write(f"\n[tool] {tool_name}(")
        sys.stdout.flush()

    def stream_tool_args(self, args_chunk: str):
        """Stream tool arguments with a clean terminal length cap to avoid JSON walls."""
        if self._quiet:
            return
        max_preview = 180
        if self._tool_args_truncated:
            return
        remaining = max_preview - self._tool_args_chars
        if len(args_chunk) <= remaining:
            sys.stdout.write(args_chunk)
            self._tool_args_chars += len(args_chunk)
        else:
            if remaining > 0:
                sys.stdout.write(args_chunk[:remaining])
            sys.stdout.write("…")
            self._tool_args_chars = max_preview
            self._tool_args_truncated = True
        sys.stdout.flush()

    def show_diff(
        self,
        path: str,
        old_content: str = None,
        new_content: str = "",
        max_lines: int = 36,
    ) -> None:
        """Render a compact colored unified diff after edit_file/write_file."""
        if self._quiet:
            return
        import difflib
        import os

        old_lines = (old_content or "").splitlines()
        new_lines = (new_content or "").splitlines()
        is_new = old_content is None

        if is_new:
            added = len(new_lines)
            removed = 0
            diff_lines = [f"+{ln}" for ln in new_lines[:max_lines]]
            omitted = max(0, len(new_lines) - max_lines)
            title_badge = (
                f"[bold green]Created[/] {escape(os.path.basename(path))} [green]+{added}[/]"
            )
        else:
            raw_diff = list(
                difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{os.path.basename(path)}",
                    tofile=f"b/{os.path.basename(path)}",
                    lineterm="",
                    n=2,
                )
            )
            if not raw_diff:
                return
            body = raw_diff[2:]  # 去掉 --- / +++ 头两行
            added = sum(1 for ln in body if ln.startswith("+") and not ln.startswith("+++"))
            removed = sum(1 for ln in body if ln.startswith("-") and not ln.startswith("---"))
            diff_lines = body[:max_lines]
            omitted = max(0, len(body) - max_lines)
            title_badge = (
                f"[bold cyan]Updated[/] {escape(os.path.basename(path))} "
                f"[green]+{added}[/] [red]-{removed}[/]"
            )

        rendered: List[str] = []
        for ln in diff_lines:
            safe_ln = escape(ln)
            if ln.startswith("@@"):
                rendered.append(f"[cyan]{safe_ln}[/]")
            elif ln.startswith("+"):
                rendered.append(f"[green]{safe_ln}[/]")
            elif ln.startswith("-"):
                rendered.append(f"[red]{safe_ln}[/]")
            else:
                rendered.append(f"[dim]{safe_ln}[/]")
        if omitted > 0:
            rendered.append(f"[dim]… (+{omitted} more lines)[/]")

        self.console.print(
            Panel(
                "\n".join(rendered) if rendered else "[dim](empty file)[/]",
                title=title_badge,
                border_style="dim",
                padding=(0, 1),
            )
        )

    def show_tool_call(self, tool_name: str, params: dict):
        """Display tool call."""
        params_str = ", ".join(f"{k}={v!r}" for k, v in params.items())
        self.console.print(f"\n[dim][tool] Calling: [bold]{tool_name}[/]({params_str})[/]")

    def show_tool_result(self, result: str, success: bool = True):
        """Display tool result."""
        color = "green" if success else "red"
        self.console.print(
            f"[dim {color}]Result: {result[:200]}{'...' if len(result) > 200 else ''}[/]"
        )

    def show_info(self, message: str):
        """Display informational message."""
        self.console.print(f"[dim cyan]{message}[/]")

    def show_plan(self, plan: List[str]):
        """Display execution plan."""
        self.console.print("\n[bold][Plan] Execution Plan:[/]")
        for i, step in enumerate(plan, 1):
            self.console.print(f"  [cyan]{i}.[/] {step}")

    def show_todos(self, todos: List[dict]):
        """Display the session todo checklist (P1-1).

        在 todo_write 执行当场渲染，内容是 LLM 生成的文本，必须 escape
        （ISSUE-020 教训：回显不可信文本前先转义）。
        """
        if todos is None:
            return
        if not todos:
            self.console.print("[dim][Todos] 清单已清空[/]")
            return
        self.console.print("[bold cyan][Todos][/]")
        for t in todos:
            content = escape(str(t.get("content", "")))
            status = t.get("status", "pending")
            if status == "completed":
                self.console.print(f"  [green]✓[/] [dim]{content}[/]")
            elif status == "in_progress":
                label = t.get("active_form") or content
                self.console.print(f"  [yellow]→[/] [bold]{escape(str(label))}[/]")
            else:
                self.console.print(f"  [dim]○[/] {content}")

    def show_tasks(self, tasks: List[dict]):
        """Display the v2 task list (TaskCreate/Update/List/Get).

        task_create/task_update 执行当场渲染，内容是 LLM 生成的文本，
        必须 escape（同 show_todos 的 ISSUE-020 教训）。
        """
        if tasks is None:
            return
        if not tasks:
            self.console.print("[dim][Tasks] 任务清单为空[/]")
            return
        self.console.print("[bold cyan][Tasks][/]")
        for t in tasks:
            tid = escape(str(t.get("id", "?")))
            subject = escape(str(t.get("subject", "")))
            status = t.get("status", "pending")
            owner = t.get("owner")
            suffix = f" [dim]（owner: {escape(str(owner))}）[/]" if owner else ""
            if status == "completed":
                self.console.print(f"  [green]✓ #{tid}[/] [dim]{subject}[/]{suffix}")
            elif status == "in_progress":
                label = t.get("active_form") or subject
                self.console.print(f"  [yellow]→ #{tid}[/] [bold]{escape(str(label))}[/]{suffix}")
            else:
                self.console.print(f"  [dim]○ #{tid}[/] {subject}{suffix}")

    def show_sub_agents(self, agents: Dict[str, dict]):
        """Display sub-agent status panel."""
        if not agents:
            return

        table = Table(title="Sub-Agents Status")
        table.add_column("Agent", style="cyan")
        table.add_column("Status", style="magenta")
        table.add_column("Progress", style="green")

        for agent_id, info in agents.items():
            status = info.get("status", "unknown")
            progress = info.get("progress", 0)

            status_style = {
                "running": "[yellow]Running[/]",
                "completed": "[green]Completed[/]",
                "failed": "[red]Failed[/]",
                "pending": "[dim]Pending[/]",
            }.get(status, status)

            table.add_row(agent_id, status_style, f"{progress * 100:.0f}%")

        self.console.print(table)

    def show_code(self, code: str, language: str = "python"):
        """Display code block with syntax highlighting."""
        syntax = Syntax(code, language, theme="monokai", line_numbers=True)
        self.console.print(syntax)

    def show_error(self, error: str):
        """Display error message."""
        self.console.print(f"\n[bold red]Error:[/] {escape(error)}")

    def show_thinking(self, message: str = "Thinking..."):
        """Show thinking indicator."""
        self.console.print(f"\n[dim yellow][*] {message}[/]")

    def show_success(self, message: str):
        """Display success message."""
        self.console.print(f"\n[bold green][OK][/]{message}")

    def confirm(self, message: str) -> bool:
        """Ask for user confirmation."""
        from rich.prompt import Confirm

        return Confirm.ask(message)

    def prompt(self, message: str = "> ") -> str:
        """Prompt for user input."""
        from rich.prompt import Prompt

        return Prompt.ask(message)

    def show_suggestion(self, suggestion) -> None:
        """Display a suggestion with Rich Panel.

        Args:
            suggestion: Suggestion object from suggestion module
        """
        self._suggestion_display.show_suggestion(suggestion)

    def show_suggestions(self, suggestions: List, title: str = "Suggestions") -> None:
        """Display multiple suggestions.

        Args:
            suggestions: List of Suggestion objects
            title: Panel title
        """
        self._suggestion_display.show_suggestions(suggestions, title)


# Global display instance
display = AgentDisplay()
