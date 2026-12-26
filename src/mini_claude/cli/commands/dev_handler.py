"""开发者高频斜杠命令：/diff、/undo、/init、/cost、/map。"""

import difflib
import os
from pathlib import Path
import subprocess

from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from .base import CommandContext, CommandHandler, CommandResult


class DevCommandHandler(CommandHandler):
    """对齐 Claude Code 的开发者效率命令集。"""

    commands = ["/diff", "/undo", "/init", "/cost", "/map"]

    async def handle(self, ctx: CommandContext) -> CommandResult:
        cmd = ctx.command
        args = (ctx.args or "").strip()

        if cmd == "/diff":
            return self._handle_diff(ctx, args)
        if cmd == "/undo":
            return self._handle_undo(ctx, args)
        if cmd == "/init":
            return self._handle_init(ctx, args)
        if cmd == "/cost":
            return self._handle_cost(ctx)
        if cmd == "/map":
            return self._handle_map(ctx, args)
        return CommandResult(handled=False)

    def _handle_diff(self, ctx: CommandContext, args: str) -> CommandResult:
        from ...config.settings import settings
        from ...utils.file_history import get_journal_entries

        ws = Path(settings.workspace_root or os.getcwd())
        diff_text = ""

        # 优先取 Git 工作区 diff（含 staged 时加 --staged）
        if (ws / ".git").exists() or any((p / ".git").exists() for p in ws.parents):
            git_args = ["git", "diff"]
            if args:
                git_args.extend(args.split())
            try:
                proc = subprocess.run(
                    git_args,
                    cwd=str(ws),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    check=False,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    diff_text = proc.stdout
            except (OSError, subprocess.TimeoutExpired):
                pass

        # 回退到会话文件修改日志（非 Git 仓库或新建未 track 文件）
        if not diff_text:
            entries = get_journal_entries()
            chunks = []
            for entry in entries:
                after = ""
                if os.path.isfile(entry.path):
                    try:
                        after = Path(entry.path).read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        after = ""
                before = entry.before_content or ""
                udiff = list(
                    difflib.unified_diff(
                        before.splitlines(),
                        after.splitlines(),
                        fromfile=f"a/{os.path.basename(entry.path)}",
                        tofile=f"b/{os.path.basename(entry.path)}",
                        lineterm="",
                    )
                )
                if udiff:
                    chunks.append("\n".join(udiff))
            diff_text = "\n\n".join(chunks)

        if not diff_text.strip():
            return CommandResult(
                handled=True, message="[dim]当前工作区和本会话均无未提交代码改动。[/]"
            )

        lines = diff_text.splitlines()
        max_show = 120
        colored = []
        for ln in lines[:max_show]:
            safe = escape(ln)
            if ln.startswith("+++") or ln.startswith("---") or ln.startswith("diff --git"):
                colored.append(f"[bold]{safe}[/]")
            elif ln.startswith("@@"):
                colored.append(f"[cyan]{safe}[/]")
            elif ln.startswith("+"):
                colored.append(f"[green]{safe}[/]")
            elif ln.startswith("-"):
                colored.append(f"[red]{safe}[/]")
            else:
                colored.append(f"[dim]{safe}[/]")
        if len(lines) > max_show:
            colored.append(f"[dim]… (+{len(lines) - max_show} more diff lines)[/]")

        ctx.display.console.print(Panel("\n".join(colored), title="Diff", border_style="cyan"))
        return CommandResult(handled=True)

    def _handle_undo(self, ctx: CommandContext, args: str) -> CommandResult:
        from ...utils.file_history import restore_since, undo_last
        from ...utils.file_tracker import record_file_snapshot

        if args.lower() == "all":
            restored = restore_since(0.0)
            if not restored:
                return CommandResult(handled=True, message="[dim]本会话没有可撤销的文件改动。[/]")
            for path, action in restored:
                if action == "restored":
                    record_file_snapshot(path)
            summary = "\n".join(f"  - {action}: {path}" for path, action in restored)
            return CommandResult(
                handled=True,
                message=f"[green]已撤销本会话全部 {len(restored)} 个文件改动：[/]\n{summary}",
            )

        res = undo_last()
        if res is None:
            return CommandResult(handled=True, message="[dim]本会话没有可撤销的文件改动。[/]")
        path, action = res
        if action == "restored":
            record_file_snapshot(path)
        return CommandResult(
            handled=True, message=f"[green]已撤销最近一次文件改动（{action}）：{path}[/]"
        )

    def _handle_init(self, ctx: CommandContext, args: str) -> CommandResult:
        from ...config.settings import settings
        from ...utils.repo_context import build_repo_map

        ws = Path(settings.workspace_root or os.getcwd())
        target = ws / "CLAUDE.md"
        force = "--force" in args.split()
        if target.is_file() and not force:
            return CommandResult(
                handled=True,
                message=(
                    f"[yellow]{target} 已存在。[/]\n"
                    "如需重新生成请运行 `/init --force`，或用 `# <规则>` / `/memory add` 增量追加。"
                ),
            )

        # 快速检测项目技术栈与常用命令
        stack = []
        commands = []
        if (ws / "pyproject.toml").is_file() or (ws / "setup.py").is_file():
            stack.append("Python")
            commands.append("- 测试：`pytest -q`")
            if (ws / "pyproject.toml").is_file():
                text = (ws / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
                if "ruff" in text:
                    commands.append("- 代码检查：`ruff check .` / `ruff format --check .`")
        if (ws / "package.json").is_file():
            stack.append("Node.js / TypeScript")
            commands.append("- 安装与测试：`npm test`")
        if (ws / "Cargo.toml").is_file():
            stack.append("Rust")
            commands.append("- 构建与测试：`cargo test`")
        if (ws / "go.mod").is_file():
            stack.append("Go")
            commands.append("- 测试：`go test ./...`")

        repo_outline = build_repo_map(str(ws), max_files=25, max_chars=2400)
        stack_str = ", ".join(stack) if stack else "通用项目"
        cmd_block = "\n".join(commands) if commands else "- 请补充本项目的构建、测试与检查命令"

        content = (
            f"# {ws.name} 项目规范（CLAUDE.md）\n\n"
            f"## 技术栈\n- {stack_str}\n\n"
            f"## 常用开发与验证命令\n{cmd_block}\n\n"
            "## 协作约定\n"
            "- 修改前先阅读相关上下文与既有测试，避免盲改。\n"
            "- 变更完成后优先运行对应的单元测试与静态检查。\n"
            "- 不要把密钥、`.env` 或个人凭证写入仓库或记忆文件。\n\n"
            f"## 核心代码结构概览\n```text\n{repo_outline}\n```\n"
        )
        target.write_text(content, encoding="utf-8")
        return CommandResult(
            handled=True,
            message=f"[green]已生成项目规范文件：{target}[/]（下次请求将自动加载给模型）",
        )

    def _handle_cost(self, ctx: CommandContext) -> CommandResult:
        from ...config.settings import settings
        from ...llm.cost import get_cost_tracker
        from ...utils.token_manager import get_token_counter

        stats = get_cost_tracker().snapshot()
        model = stats.last_model or settings.default_model
        counter = get_token_counter(model)
        ctx_win = counter.limits.context_window
        ctx_pct = min(100.0, (stats.last_context_tokens / max(ctx_win, 1)) * 100.0)

        table = Table(title="Session Usage & Cost")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")
        table.add_row("Model", model)
        table.add_row("LLM Calls", str(stats.llm_calls))
        table.add_row("Prompt Tokens", f"{stats.prompt_tokens:,}")
        table.add_row("Completion Tokens", f"{stats.completion_tokens:,}")
        table.add_row(
            "Cached Read Tokens", f"{stats.cached_tokens:,} ({stats.cache_hit_rate * 100:.1f}%)"
        )
        if stats.cache_write_tokens:
            table.add_row("Cache Write Tokens", f"{stats.cache_write_tokens:,}")
        if stats.reasoning_tokens:
            table.add_row("Reasoning Tokens", f"{stats.reasoning_tokens:,}")
        table.add_row(
            "Last Context Window", f"{stats.last_context_tokens:,} / {ctx_win:,} ({ctx_pct:.1f}%)"
        )
        cost_str = (
            f"${stats.total_cost_usd:.5f} USD"
            if stats.total_cost_usd > 0
            else "$0.00 (local/unpriced)"
        )
        table.add_row("Estimated Cost", cost_str)

        ctx.display.console.print(table)
        return CommandResult(handled=True)

    def _handle_map(self, ctx: CommandContext, args: str) -> CommandResult:
        from ...config.settings import settings
        from ...utils.repo_context import build_repo_map

        ws = settings.workspace_root or os.getcwd()
        target = (
            args if (args and os.path.isabs(args)) else (os.path.join(ws, args) if args else ws)
        )
        outline = build_repo_map(target, max_files=60, max_chars=5000)
        ctx.display.console.print(Panel(escape(outline), title="Repo Map", border_style="blue"))
        return CommandResult(handled=True)

    def get_help_text(self) -> str:
        return (
            "/diff - Show workspace or session diff\n"
            "/undo [all] - Undo last (or all) session file edits\n"
            "/init [--force] - Generate CLAUDE.md project guide\n"
            "/cost - Show token usage, cache hit rate & cost\n"
            "/map [path] - Print codebase symbol map"
        )
