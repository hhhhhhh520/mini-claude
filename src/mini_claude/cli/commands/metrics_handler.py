"""Status and token usage command handler.

Commands:
    /status - Show session status (including token usage)
    /tokens - Show detailed token usage
"""

from rich.table import Table
from langchain_core.messages import AIMessage

from .base import CommandHandler, CommandContext, CommandResult
from ...utils.token_manager import get_token_counter
from ...config.settings import settings


class MetricsCommandHandler(CommandHandler):
    """Handle /status and /tokens commands."""

    commands = ["/status", "/tokens"]

    async def handle(self, ctx: CommandContext) -> CommandResult:
        """Handle status and token commands."""
        if ctx.command == "/status":
            return self._show_status(ctx)

        if ctx.command == "/tokens":
            return self._show_tokens(ctx)

        return CommandResult(handled=False)

    def _get_messages_for_counting(self, ctx: CommandContext) -> list:
        """Convert messages to dict format for token counting."""
        messages_for_count = []
        for msg in ctx.messages:
            if isinstance(msg, dict):
                messages_for_count.append(msg)
            else:
                role = (
                    "user"
                    if hasattr(msg, "content") and not isinstance(msg, AIMessage)
                    else "assistant"
                )
                if hasattr(msg, "content"):
                    messages_for_count.append({"role": role, "content": msg.content})
        return messages_for_count

    def _show_status(self, ctx: CommandContext) -> CommandResult:
        """Show session status with token usage."""
        model = settings.default_model
        token_counter = get_token_counter(model)

        messages_for_count = self._get_messages_for_counting(ctx)
        stats = token_counter.get_usage_stats(messages_for_count)

        ctx.display.console.print(f"[dim]Messages in history: {len(ctx.messages)}[/]")
        ctx.display.console.print(f"[dim]Thread ID: {ctx.thread_id}[/]")
        ctx.display.console.print(f"[dim]Model: {model}[/]")
        ctx.display.console.print(
            f"[dim]Tokens: {stats['current_tokens']} / {stats['token_budget']} "
            f"({stats['usage_percent']}%)[/]"
        )

        if stats["is_near_limit"]:
            ctx.display.console.print("[yellow]Warning Approaching token limit[/]")

        return CommandResult(handled=True)

    def _show_tokens(self, ctx: CommandContext) -> CommandResult:
        """Show detailed token usage."""
        model = settings.default_model
        token_counter = get_token_counter(model)

        messages_for_count = self._get_messages_for_counting(ctx)
        stats = token_counter.get_usage_stats(messages_for_count)

        table = Table(title="Token Usage Statistics")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")

        table.add_row("Model", stats["model"])
        table.add_row("Context Window", str(stats["context_window"]))
        table.add_row("Token Budget", str(stats["token_budget"]))
        table.add_row("Current Tokens", str(stats["current_tokens"]))
        table.add_row("Usage", f"{stats['usage_percent']}%")
        table.add_row("Available", str(stats["available_for_input"]))
        table.add_row("Reserved Output", str(stats["reserved_output"]))

        ctx.display.console.print(table)

        if stats["is_over_budget"]:
            ctx.display.console.print("[red]X Token budget exceeded![/]")
        elif stats["is_near_limit"]:
            ctx.display.console.print("[yellow]Warning Approaching token limit[/]")
        else:
            ctx.display.console.print("[green]OK Within budget[/]")

        return CommandResult(handled=True)

    def get_help_text(self) -> str:
        """Get help text for status commands."""
        return (
            "/status - Show session status (including token usage)\n"
            "/tokens - Show detailed token usage"
        )
