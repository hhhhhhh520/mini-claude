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


class AgentDisplay:
    """Rich-based display for agent interactions."""

    def __init__(self):
        # Force UTF-8 encoding for Windows (skip in test environment)
        if sys.platform == "win32" and "pytest" not in sys.modules:
            sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
            sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
        self.console = Console()
        self._streaming_text = ""
        self._last_streamed_text = ""
        self._is_streaming = False
        self._is_streaming_tool = False
        self._streamed = False  # Whether streaming text output was used in current turn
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
        self._streaming_text = ""
        self._last_streamed_text = ""
        self._is_streaming = True
        self._is_streaming_tool = False
        self._streamed = True
        self.console.print("\n[bold blue]Assistant:[/] ", end="")

    def stream_token(self, token: str):
        """Stream a single token."""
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
        if self._is_streaming_tool:
            sys.stdout.write(")\n")
            sys.stdout.flush()
            self._is_streaming_tool = False
            self._is_streaming = False
        elif self._is_streaming:
            print()  # New line after streaming
            self._is_streaming = False
            # Don't re-render - content was already printed during streaming
            # This avoids duplicate output

    def show_tool_call_start(self, tool_name: str):
        """Display tool call start (for streaming)."""
        if self._is_streaming_tool:
            sys.stdout.write(")")
        elif self._is_streaming:
            print()
        self._streaming_text = ""
        self._is_streaming = True
        self._is_streaming_tool = True
        self._current_tool = tool_name
        # Use sys.stdout for immediate output on Windows
        sys.stdout.write(f"\n[tool] {tool_name}(")
        sys.stdout.flush()

    def stream_tool_args(self, args_chunk: str):
        """Stream tool arguments (code content)."""
        sys.stdout.write(args_chunk)
        sys.stdout.flush()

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
