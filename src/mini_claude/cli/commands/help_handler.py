"""Help command handler for displaying help information.

Commands:
    /help - Show help
    /? - Show help
    /exit, /quit, /q - Exit REPL
    /clear - Clear screen
    /model [name] - Show current model or hot-switch to <name>
    /think [off|low|high|auto] - Show or switch model thinking depth
"""

from rich.panel import Panel

from .base import CommandHandler, CommandContext, CommandResult


class HelpCommandHandler(CommandHandler):
    """Handle help and basic commands."""

    commands = [
        "/help",
        "/?",
        "/exit",
        "/quit",
        "/q",
        "/clear",
        "/model",
        "/think",
    ]

    async def handle(self, ctx: CommandContext) -> CommandResult:
        """Handle help and basic commands."""
        cmd = ctx.command

        if cmd in ("/exit", "/quit", "/q"):
            return CommandResult(
                handled=True,
                message="[dim]Goodbye![/]",
                exit_repl=True,
            )

        if cmd in ("/help", "/?"):
            return self._show_help(ctx)

        if cmd == "/clear":
            ctx.display.console.clear()
            return CommandResult(handled=True)

        if cmd == "/model":
            # P4-4：热切换——改 settings.default_model 并重建 provider 单例
            from ...agent.nodes import _shared
            from ...config.settings import settings as app_settings

            args = (ctx.args or "").strip()
            if not args:
                return CommandResult(
                    handled=True,
                    message=f"当前模型: {app_settings.default_model}\n"
                    "切换: /model <model-name>（.env 的 DEFAULT_MODEL 仍是下次启动默认）",
                )
            old = app_settings.default_model
            app_settings.default_model = args
            _shared.rebuild_llm_provider(args)
            return CommandResult(
                handled=True,
                message=f"模型已切换: {old} → {args}\n"
                "（本会话即时生效，含子代理；.env 默认值未改动）",
            )

        if cmd == "/think":
            from ...config.settings import settings as app_settings

            args = (ctx.args or "").strip().lower()
            cur = getattr(app_settings, "thinking_level", "auto") or "auto"
            if not args:
                desc = {
                    "auto": "模型默认（不传额外参数）",
                    "off": "关闭思考（最快，防小模型打转）",
                    "low": "低深度思考",
                    "high": "高深度思考",
                }.get(cur, cur)
                return CommandResult(
                    handled=True,
                    message=f"当前思考深度: {cur}（{desc}）\n"
                    "切换: /think <off|low|high|auto>（支持本地 Spark-X2.6 / 思考模型即时生效）",
                )
            if args == "default":
                args = "auto"
            if args not in ("off", "low", "high", "auto"):
                return CommandResult(
                    handled=True,
                    error=f"无效思考深度: {args!r}（可选: off / low / high / auto）",
                )
            app_settings.thinking_level = args
            return CommandResult(
                handled=True,
                message=f"思考深度已切换: {cur} → {args}（本会话即时生效，状态栏同步更新）",
            )

        return CommandResult(handled=False)

    def _show_help(self, ctx: CommandContext) -> CommandResult:
        """Display help information."""
        help_text = """[bold]Commands:[/]
/help - Show this help
/exit, /quit, /q - Exit REPL
/clear - Clear screen
/model [name] - Show current model or hot-switch to <name>
/think [off|low|high|auto] - Show or switch thinking depth (Spark-X2.6 / reasoning models)
/status - Show session status (including token usage)
/tokens - Show detailed token usage
/metrics - Show Prometheus metrics
/alerts - Show active alerts and alert status
/reset - Clear conversation history
/thread <id> - Switch to a new thread
/resume <id> - Resume a saved thread (with checkpoint recovery)
/interrupted - List interrupted sessions available for recovery
/save [id] - Save current session
/load <id> - Load a saved session
/sessions - List saved sessions
/profile - View or edit user profile
/cache - View or manage tool cache
/export-log [format] [path] - Export execution log (json/markdown/html)
/reload-config - Reload configuration from .env file
/config-watch [start|stop|status] - Manage config file watching
/skills - List all available skills
/skill <name> [args] - Invoke a skill
/mcp [connect|disconnect|reload] - Manage MCP servers and tools
/rewind [n] - List turn checkpoints or rewind to #n (fork re-run)
/compact [指令] - Compact conversation history (custom summary focus optional)
/add-dir [dir] - Add a working directory for this session (no args: list roots)
/permissions [mode] - View or switch permission mode (shift+tab cycles)
/hooks - View configured hooks (PreToolUse/PostToolUse/Stop)
/diff - Show git/session unified diff
/undo [all] - Undo last (or all) session file edits
/init [--force] - Scan repository and generate CLAUDE.md
/cost - Show token usage, prompt cache hit rate & estimated cost
/map [path] - Display codebase symbol outline map
!command - Execute a shell command directly in current session (bypass LLM)
@path - Fuzzy-complete and attach workspace files or images inline
# text - Quick-save a memory note into project CLAUDE.md"""

        ctx.display.console.print(Panel.fit(help_text, title="Help"))
        return CommandResult(handled=True)

    def get_help_text(self) -> str:
        """Get help text for basic commands."""
        return (
            "/help, /? - Show this help\n"
            "/exit, /quit, /q - Exit REPL\n"
            "/clear - Clear screen\n"
            "/model [name] - Show current model or hot-switch to <name>\n"
            "/think [off|low|high|auto] - Show or switch thinking depth"
        )
