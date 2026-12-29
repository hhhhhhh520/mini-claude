"""Main CLI entry point."""

import asyncio
from typing import Optional

import click
from dotenv import load_dotenv
from rich.panel import Panel

from ..config.settings import settings
from ..tools import execute_tool
from .display import display
from .repl import REPLSession

# 模块首次导入时的默认工作区快照（用于区分“未显式配置”与“外部/测试显式改写 settings.workspace_root”）
_INITIAL_DEFAULT_WORKSPACE = settings.workspace_root


async def _execute_ask_tool(tool_name: str, tool_args: dict) -> str:
    """ask 模式的单工具执行：确认类异常就地翻译成工具错误回流给 LLM。

    ask 无法交互确认——三类确认异常若裸抛会打崩整个工具循环（实测：
    PathConfirmationRequired 把 run_single 变成顶层"模型调用失败"）。
    REPL 图路径的对应处理见 agent/nodes/_act_helpers.py（转 WAITING_CONFIRMATION）。
    """
    from ..mcp.bridge import McpConfirmationRequired
    from ..permissions.manager import PermissionAskRequired
    from ..utils.safety import PathConfirmationRequired

    try:
        return await execute_tool(tool_name, tool_args)
    except PathConfirmationRequired as e:
        return (
            "工具执行被拒：路径需要用户确认，ask 模式无法交互确认。\n"
            f"路径：{e.path}\n原因：{e.reason}\n"
            f"沙箱根（相对路径基于此）：{settings.workspace_root}\n"
            "请改用沙箱内路径；或在 REPL 模式用 /add-dir 添加该目录后再试。"
        )
    except McpConfirmationRequired as e:
        return (
            "工具执行被拒：MCP 工具未放行，ask 模式无法交互确认。\n"
            f"MCP 工具：{e.server}/{e.tool}\n请改用其他工具或方式完成任务。"
        )
    except PermissionAskRequired as e:
        return (
            "工具执行被拒：权限裁决为 ask，ask 模式无法交互确认。\n"
            f"工具：{e.tool}（主参数：{e.arg}）\n请改用其他方式，或在 REPL 模式重试。"
        )


def _build_ask_llm(model: Optional[str] = None):
    """ask 链路的 LLM 构造缝（依赖注入点）。

    测试经 monkeypatch 本函数注入 fake，而不是全局替换 LLMProvider 类——
    类替换会波及补丁窗口内的一切构造点（2026-10-02 导入期单例事故的根源）。
    """
    from ..llm.provider import LLMProvider

    return LLMProvider(model=model)


def load_environment():
    """Load environment variables (process env > cwd .env > ~/.mini-claude/.env)
    and sync newly loaded LLM settings into the already-instantiated settings singleton.
    """
    import os
    from pathlib import Path

    # 1) 仅加载当前工作目录（cwd）的 .env——不用无参 load_dotenv()，避免 usecwd=False 顺着源码目录错载安装根 .env
    cwd_env = Path.cwd() / ".env"
    if cwd_env.is_file():
        load_dotenv(dotenv_path=cwd_env, override=False)
    # 2) 用户级全局默认 ~/.mini-claude/.env（仅补缺，对齐 ~/.mini-claude/{CLAUDE.md,settings.json,mcp.json}）
    user_env = Path.home() / ".mini-claude" / ".env"
    if user_env.is_file():
        load_dotenv(dotenv_path=user_env, override=False)

    # settings 单例在模块导入期已构造，这里将新载入的环境变量同步回 settings
    if os.environ.get("DEFAULT_MODEL"):
        settings.default_model = os.environ["DEFAULT_MODEL"]
    if os.environ.get("OPENAI_BASE_URL"):
        settings.openai_base_url = os.environ["OPENAI_BASE_URL"]
    if os.environ.get("OPENAI_API_KEY"):
        settings.openai_api_key = os.environ["OPENAI_API_KEY"]
    if os.environ.get("ANTHROPIC_API_KEY"):
        settings.anthropic_api_key = os.environ["ANTHROPIC_API_KEY"]
    if os.environ.get("GOOGLE_API_KEY"):
        settings.google_api_key = os.environ["GOOGLE_API_KEY"]
    if os.environ.get("WORKSPACE_ROOT"):
        settings.workspace_root = os.path.abspath(os.path.expanduser(os.environ["WORKSPACE_ROOT"]))
    if os.environ.get("THINKING_LEVEL"):
        raw_think = os.environ["THINKING_LEVEL"].strip().lower()
        if raw_think == "default":
            raw_think = "auto"
        if raw_think in ("auto", "off", "low", "high"):
            settings.thinking_level = raw_think


def _resolve_cli_workspace(explicit_workspace: Optional[str] = None) -> str:
    """解析 CLI/REPL 启动时的实际工作区目录。

    优先级：
    1. 显式传入 `--workspace / -w`；
    2. 进程环境变量或 `.env` 显式配置的 `WORKSPACE_ROOT`；
    3. 当前 `settings.workspace_root` 若已被调用方/测试显式改为其他存在的目录，予以保留；
    4. 默认 `./workspace`：存在则沿用，不存在则自动回退为当前真实目录 `os.getcwd()`
       （与 Claude Code 一致，避免在无 `./workspace` 子目录的任意目录启动时 `list_dir(".")` 报 WinError 3）。
    """
    import os

    if explicit_workspace:
        return os.path.abspath(os.path.expanduser(explicit_workspace))

    env_ws = os.environ.get("WORKSPACE_ROOT", "").strip()
    if env_ws:
        return os.path.abspath(os.path.expanduser(env_ws))

    default_ws = os.path.abspath("./workspace")
    current_ws = getattr(settings, "workspace_root", "") or ""
    default_norms = {
        os.path.normcase(default_ws),
        os.path.normcase(os.path.abspath(_INITIAL_DEFAULT_WORKSPACE)),
    }
    if (
        current_ws
        and os.path.isdir(current_ws)
        and os.path.normcase(os.path.abspath(current_ws)) not in default_norms
    ):
        return os.path.abspath(current_ws)
    if os.path.isdir(default_ws):
        return default_ws
    return os.getcwd()


def _suppress_third_party_stdout_noise():
    """P0-3：第三方库（litellm）出错时往 stdout 打广告，污染 --json。

    Best-effort：litellm 未装也不炸；正常人类输出不受影响。
    """
    import os

    os.environ.setdefault("LITELLM_LOG", "ERROR")
    # 不设此项时 litellm 启动会去 GitHub 拉远程 model cost map，
    # 网络不通/SSL 失败要空等约 8 秒（本机实测）才回退本地副本。
    # 关掉不影响功能：成本表本就有随包本地副本。
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    try:
        import litellm

        litellm.suppress_debug_info = True
    except ImportError:
        pass


def init_logging():
    """Initialize logging system."""
    from ..utils.logger import init_logging_from_settings

    init_logging_from_settings()


def _has_pipe_data_available(fd: int, wait_ms: int = 30) -> bool:
    """非阻塞探测管道 fd 是否有可读数据（防止在子进程/CI 空闲继承管道上无限阻塞）。"""
    import os
    import stat
    import time

    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return True
    if stat.S_ISREG(mode):
        return True

    if os.name == "nt":
        try:
            import ctypes
            import msvcrt

            handle = msvcrt.get_osfhandle(fd)
            avail = ctypes.c_ulong(0)
            peek = ctypes.windll.kernel32.PeekNamedPipe
            # 最多等待 wait_ms 让上游管道写出首批字节
            deadline = time.monotonic() + (wait_ms / 1000.0)
            while True:
                ok = peek(
                    ctypes.c_void_p(handle),
                    None,
                    0,
                    None,
                    ctypes.byref(avail),
                    None,
                )
                if not ok:
                    return False  # 管道已断开或非命名管道
                if avail.value > 0:
                    return True
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.005)
        except Exception:
            return False
    else:
        try:
            import select

            ready, _, _ = select.select([fd], [], [], wait_ms / 1000.0)
            return bool(ready)
        except Exception:
            return False


def _read_piped_stdin(has_prompt: bool = False) -> str:
    """安全读取管道传入的 stdin 内容；交互终端或空闲继承管道返回空串，绝不死等。"""
    import io
    import sys

    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        if has_prompt:
            try:
                fd = sys.stdin.fileno()
            except (AttributeError, io.UnsupportedOperation, OSError):
                # 内存流（如 Click CliRunner 的 StringIO/BytesIO）可直接非阻塞读
                data = sys.stdin.read()
                return data.strip() if isinstance(data, str) else ""
            if not _has_pipe_data_available(fd):
                return ""
        data = sys.stdin.read()
        return data.strip() if isinstance(data, str) else ""
    except Exception:
        return ""


def _apply_permission_mode_option(mode_str: Optional[str]) -> None:
    """应用 CLI 启动参数指定的权限模式（default/accept_edits/plan/bypass）。"""
    if not mode_str:
        return
    from ..permissions.manager import get_permission_manager
    from ..permissions.mode import PermissionMode

    try:
        pm_mode = PermissionMode(mode_str.strip().lower())
    except ValueError as e:
        raise click.BadParameter(
            f"无效权限模式 {mode_str!r}（可选：default / accept_edits / plan / bypass）"
        ) from e
    get_permission_manager().set_mode(pm_mode)


def _find_latest_checkpoint_thread(db_path: str) -> Optional[str]:
    """查找 SQLite checkpoints 表中最近活跃的 thread_id（供 -c / --continue 续跑）。"""
    import os
    import sqlite3

    if not db_path or not os.path.isfile(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.execute("SELECT thread_id FROM checkpoints ORDER BY rowid DESC LIMIT 1")
            row = cur.fetchone()
            return str(row[0]) if row and row[0] else None
        finally:
            conn.close()
    except sqlite3.Error:
        return None


class _MiniClaudeGroup(click.Group):
    """支持 `mini-claude -p [选项...] "prompt"` 任意参数顺序的顶层命令组（对齐 `claude -p`）。"""

    def resolve_command(self, ctx, args):
        if args and args[0] in self.commands:
            return super().resolve_command(ctx, args)
        if args and ctx.params.get("print_mode"):
            # 将 `-p` 后余下的位置词合并为 prompt，交给 `ask --full`
            return "ask", self.commands["ask"], ["--full", " ".join(args)]
        return super().resolve_command(ctx, args)


@click.group(cls=_MiniClaudeGroup, invoke_without_command=True)
@click.option("--model", "-m", default=None, help="Model to use")
@click.option("--workspace", "-w", default=None, help="Workspace directory")
@click.option("--debug", is_flag=True, help="Enable debug mode")
@click.option(
    "--print",
    "-p",
    "print_mode",
    is_flag=True,
    help="Non-interactive full-agent print mode (like `claude -p`); accepts prompt or piped stdin",
)
@click.option(
    "--continue",
    "-c",
    "continue_last",
    is_flag=True,
    help="Auto-continue the most recent REPL session without prompting",
)
@click.option(
    "--resume",
    "-r",
    "resume_thread",
    default=None,
    help="Resume a specific REPL session thread_id",
)
@click.option(
    "--permission-mode",
    type=click.Choice(["default", "accept_edits", "plan", "bypass"], case_sensitive=False),
    default=None,
    help="Initial permission mode",
)
@click.option("--max-turns", type=int, default=None, help="Maximum agent iterations/tool rounds")
@click.option(
    "--output-format",
    type=click.Choice(["text", "json", "stream-json"], case_sensitive=False),
    default="text",
    help="Output format for headless -p/ask mode (text, json, stream-json)",
)
@click.option(
    "--image",
    "-i",
    "images",
    multiple=True,
    help="Attach local image file(s) for multimodal prompts",
)
@click.pass_context
def main(
    ctx,
    model: Optional[str],
    workspace: str,
    debug: bool,
    print_mode: bool,
    continue_last: bool,
    resume_thread: Optional[str],
    permission_mode: Optional[str],
    max_turns: Optional[int],
    output_format: str,
    images: tuple,
):
    """Mini Claude Code - A multi-agent CLI assistant."""
    load_environment()
    settings.workspace_root = _resolve_cli_workspace(workspace)
    _suppress_third_party_stdout_noise()
    if debug:
        # ISSUE-017：--debug 不再是死参数——它把日志级别提到 DEBUG
        # （与 repl 里写 settings.workspace_root 同构；init_logging 之前生效）。
        settings.log_level = "DEBUG"
    init_logging()
    _apply_permission_mode_option(permission_mode)
    if max_turns is not None and max_turns > 0:
        settings.max_iterations = min(max_turns, 100)
        settings.ask_max_tool_rounds = max_turns

    ctx.ensure_object(dict)
    ctx.obj["model"] = model
    ctx.obj["workspace"] = workspace
    ctx.obj["debug"] = debug
    ctx.obj["continue_last"] = continue_last
    ctx.obj["resume_thread"] = resume_thread
    ctx.obj["permission_mode"] = permission_mode
    ctx.obj["max_turns"] = max_turns
    ctx.obj["output_format"] = (output_format or "text").lower()
    ctx.obj["images"] = list(images or ())

    # If no subcommand: -p/--print goes headless full-agent mode (stdin-only); otherwise enter REPL
    if ctx.invoked_subcommand is None:
        if print_mode:
            ctx.invoke(
                ask,
                prompt="",
                model=model,
                output_json=(ctx.obj["output_format"] == "json"),
                output_format=ctx.obj["output_format"],
                full=True,
                max_turns=max_turns,
                permission_mode=permission_mode,
                images=images,
            )
        else:
            ctx.invoke(repl)


@main.command()
@click.pass_context
def repl(ctx):
    """Start interactive REPL mode."""
    from mini_claude.config.settings import settings

    # Update workspace & model from group context (fallback to cwd when default ./workspace absent)
    workspace = (ctx.obj or {}).get("workspace")
    settings.workspace_root = _resolve_cli_workspace(workspace)

    selected_model = (ctx.obj or {}).get("model")
    if selected_model:
        from ..agent.nodes import _shared

        settings.default_model = selected_model
        _shared.rebuild_llm_provider(selected_model)

    continue_last = bool((ctx.obj or {}).get("continue_last"))
    resume_thread = (ctx.obj or {}).get("resume_thread")
    initial_thread = resume_thread
    if continue_last and not initial_thread:
        initial_thread = _find_latest_checkpoint_thread(settings.session_db_path)

    # Show workspace & model info
    display.console.print(
        f"[dim]Workspace: {settings.workspace_root} | Model: {settings.default_model}[/]"
    )

    # Start REPL session
    session = REPLSession(
        auto_continue=bool(continue_last or resume_thread),
        initial_thread_id=initial_thread,
    )
    session.initialize()

    try:
        asyncio.run(session.run_graph())  # 使用 LangGraph 状态机
    except KeyboardInterrupt:
        display.console.print("\n[dim]Goodbye![/]")


@main.command()
@click.argument("prompt", required=False, default="")
@click.option("--model", "-m", default=None, help="Model to use")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.option(
    "--output-format",
    type=click.Choice(["text", "json", "stream-json"], case_sensitive=False),
    default=None,
    help="Output format (text, json, stream-json)",
)
@click.option(
    "--full",
    is_flag=True,
    help="走完整 LangGraph 主循环（多步工具/错误恢复/子Agent，慢但能多轮）；默认只做快捷两步问答，多步任务请加 --full。",
)
@click.option("--max-turns", type=int, default=None, help="Maximum agent iterations/tool rounds")
@click.option(
    "--permission-mode",
    type=click.Choice(["default", "accept_edits", "plan", "bypass"], case_sensitive=False),
    default=None,
    help="Permission mode for this run",
)
@click.option(
    "--image",
    "-i",
    "images",
    multiple=True,
    help="Attach local image file(s) for multimodal prompt",
)
@click.pass_context
def ask(
    ctx,
    prompt: str,
    model: Optional[str],
    output_json: bool,
    output_format: Optional[str],
    full: bool,
    max_turns: Optional[int],
    permission_mode: Optional[str],
    images: tuple,
):
    """Execute a single prompt (or piped stdin) and exit.

    默认是快捷多轮工具问答；加 --full（或使用顶层 -p）走完整主循环，
    支持 stdin 管道输入（如 `git diff | mini-claude -p "review"`）。
    """
    import json
    import traceback
    from ..llm.cost import extract_usage_dict, get_cost_tracker
    from ..llm.provider import build_multimodal_user_content, convert_tools_to_litellm
    from ..tools import get_llm_tools
    from ..utils.logger import get_logger
    from .completer import expand_file_mentions

    logger = get_logger(__name__)
    debug = bool((ctx.obj or {}).get("debug"))

    load_environment()

    from mini_claude.config.settings import settings as _ask_settings

    effective_format = (
        output_format
        or ("json" if output_json else None)
        or (ctx.obj or {}).get("output_format")
        or "text"
    ).lower()
    is_json_mode = output_json or effective_format == "json"
    is_stream_json = effective_format == "stream-json"
    quiet_visuals = is_json_mode or is_stream_json

    _apply_permission_mode_option(permission_mode)
    if max_turns is not None and max_turns > 0:
        _ask_settings.max_iterations = min(max_turns, 100)
        _ask_settings.ask_max_tool_rounds = max_turns

    # --workspace 与 --model 对 ask（含 --full）统一生效；未传 -w 且默认 ./workspace 不存在时回退 cwd
    _ask_workspace = (ctx.obj or {}).get("workspace")
    _ask_settings.workspace_root = _resolve_cli_workspace(_ask_workspace)

    effective_model = model or (ctx.obj or {}).get("model")
    if effective_model:
        _ask_settings.default_model = effective_model
        if full:
            from ..agent.nodes import _shared

            _shared.rebuild_llm_provider(effective_model)

    # 读取管道 stdin 并与位置 prompt 合并（已传 prompt 时非阻塞探测管道防子进程挂死）
    prompt_text = (prompt or "").strip()
    piped_stdin = _read_piped_stdin(has_prompt=bool(prompt_text))
    if piped_stdin and prompt_text:
        combined_prompt = f"{prompt_text}\n\n<stdin>\n{piped_stdin}\n</stdin>"
    elif piped_stdin:
        combined_prompt = piped_stdin
    else:
        combined_prompt = prompt_text

    if not combined_prompt:
        msg = "Error: 请提供 prompt 参数或通过 stdin 管道传入内容。"
        if is_json_mode or is_stream_json:
            print(json.dumps({"error": msg}, ensure_ascii=False))
        else:
            display.show_error(msg)
        raise SystemExit(2)

    # 展开 @文件 / @图片 引用并合并显式 --image 参数
    expanded_prompt, _, mention_images = expand_file_mentions(
        combined_prompt, _ask_settings.workspace_root
    )
    all_images = list(images or ()) + [
        img for img in ((ctx.obj or {}).get("images") or ()) if img not in (images or ())
    ]
    for img in mention_images:
        if img not in all_images:
            all_images.append(img)
    user_msg_content = (
        build_multimodal_user_content(expanded_prompt, all_images)
        if all_images
        else expanded_prompt
    )
    prompt = expanded_prompt

    if is_stream_json:
        print(
            json.dumps(
                {
                    "type": "init",
                    "workspace": _ask_settings.workspace_root,
                    "model": _ask_settings.default_model,
                    "mode": "full" if full else "ask",
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    elif not quiet_visuals:
        display.console.print(f"[dim]Workspace: {_ask_settings.workspace_root}[/]")

    def _error_payload(e: Exception) -> dict:
        # P1-7：错误原文保留给脚本，中文 hint 给人看（复用 health 分类器）。
        payload = {"error": str(e)}
        try:
            from ..monitoring.health import classify_model_error

            hint = classify_model_error(str(e))
            if hint:
                payload["hint"] = hint
        except Exception:
            pass
        return payload

    def _show_error(e: Exception) -> None:
        display.show_error(str(e))
        try:
            from rich.markup import escape

            from ..monitoring.health import classify_model_error

            hint = classify_model_error(str(e))
            if hint:
                # 分类器当前恒返常量，但别把 markup 注入面留给未来的改动。
                display.console.print(f"[yellow]下一步：{escape(hint)}[/]")
        except Exception:
            pass

    async def _cleanup_background() -> None:
        from ..tools._http import close_shared_client
        from ..tools.bash import (
            cleanup_all_background_processes,
            get_background_process_count,
        )

        if get_background_process_count() > 0:
            if not quiet_visuals:
                display.console.print("[dim]清理后台进程...[/]")
            await cleanup_all_background_processes()
        # 共享 httpx client（web 工具）连接收口——与后台进程/checkpoint 同级纪律
        await close_shared_client()

    async def run_full():
        """P1-6：完整主循环单发版（无 checkpoint，不污染 REPL 会话）."""
        import contextlib
        import sys as _sys

        from ..agent.graph import build_agent_graph_no_checkpoint
        from ..agent.state import create_initial_state

        if not quiet_visuals:
            display.user_message(prompt)
            display._streamed = False
            display._last_streamed_text = ""
            display.show_thinking()

        # MCP 自动连接（P2）：配置了 mcp.json 就连接，单命令模式也能用远端工具；
        # 失败只提示不阻断。--json / stream-json 下提示必须走 stderr
        try:
            from ..mcp.manager import auto_connect_on_startup

            _out = (
                contextlib.redirect_stdout(_sys.stderr)
                if quiet_visuals
                else contextlib.nullcontext()
            )
            with _out:
                connected, errors = await auto_connect_on_startup()
                for name, err in errors.items():
                    display.console.print(f"[yellow]MCP server {name} 连接失败：{err}[/]")
                if connected:
                    display.console.print(f"[dim]MCP 已连接: {', '.join(connected)}[/]")
        except Exception as e:
            if quiet_visuals:
                with contextlib.redirect_stdout(_sys.stderr):
                    display.show_error(f"MCP 自动连接失败：{e}")
            else:
                display.show_error(f"MCP 自动连接失败：{e}")

        graph = build_agent_graph_no_checkpoint()
        old_quiet = getattr(display, "_quiet", False)
        display._quiet = quiet_visuals
        try:
            init_state = create_initial_state(
                prompt,
                [],
                message_content=user_msg_content if all_images else None,
            )
            # --json / stream-json 下图节点里的 display 直打 stdout，整段重定向到 stderr
            if quiet_visuals:
                with contextlib.redirect_stdout(_sys.stderr):
                    result = await graph.ainvoke(
                        init_state,
                        {"recursion_limit": max(50, _ask_settings.max_iterations * 4)},
                    )
            else:
                result = await graph.ainvoke(
                    init_state,
                    {"recursion_limit": max(50, _ask_settings.max_iterations * 4)},
                )
            from langchain_core.messages import ToolMessage as _ToolMessage

            from ..agent.state import StopReason as _StopReason

            messages = result.get("messages", [])
            last = messages[-1] if messages else None
            if isinstance(last, _ToolMessage):
                # 迭代上限恰好落在工具执行后：向前找最近一条有文本的助手回复，避免把原始工具日志冒充助手回复
                result_text = ""
                for msg in reversed(messages):
                    if isinstance(msg, _ToolMessage):
                        continue
                    txt = (getattr(msg, "content", "") or "").strip()
                    if txt and getattr(msg, "type", "ai") != "human":
                        result_text = txt
                        break
                stop_note = (
                    f"（已达到最大轮数上限 {_ask_settings.max_iterations}，执行提前结束；"
                    "可增大 --max-turns 后继续）"
                )
                result_text = f"{result_text}\n\n{stop_note}" if result_text else stop_note
            else:
                result_text = (getattr(last, "content", "") if last is not None else "") or ""
                if (
                    result.get("stop_reason") == _StopReason.MAX_ITERATIONS
                    and "最大轮数" not in result_text
                ):
                    result_text = (
                        f"{result_text}\n\n"
                        f"（已达到最大轮数上限 {_ask_settings.max_iterations}，执行已停止）"
                    ).strip()
            if not quiet_visuals:
                last_streamed = getattr(display, "_last_streamed_text", "")
                already_streamed_final = (
                    display._streamed
                    and bool(last_streamed.strip())
                    and last_streamed.strip() == result_text.strip()
                )
                if not already_streamed_final:
                    display.agent_message(result_text)
            return result_text
        except Exception as e:
            logger.error(f"ask --full failed: {e}", exc_info=debug)
            if debug:
                traceback.print_exc()
            if is_stream_json:
                print(json.dumps({"type": "error", **_error_payload(e)}, ensure_ascii=False))
            elif is_json_mode:
                print(json.dumps(_error_payload(e), ensure_ascii=False))
            else:
                _show_error(e)
            raise SystemExit(1)
        finally:
            display._quiet = old_quiet
            # SessionEnd hook：ask 会话收尾（资源清理前触发）
            try:
                from ..hooks.dispatcher import get_hook_dispatcher

                await get_hook_dispatcher().dispatch_session_end(reason="exit", thread_id="ask")
            except Exception as se_err:
                logger.debug("session end hook failed", error=str(se_err))
            await _cleanup_background()

    async def run_single():
        llm = _build_ask_llm(effective_model)

        # SessionStart hook（P5 尾部事件）：ask 的一次执行即一个会话，
        # 与 REPL 同语义——非阻断，stdout/additionalContext 并入本次上下文
        start_context = ""
        try:
            from ..hooks.dispatcher import get_hook_dispatcher

            _, _, start_context = await get_hook_dispatcher().dispatch_session_start(
                source="startup", thread_id="ask"
            )
        except Exception as ss_err:
            logger.debug("session start hook failed", error=str(ss_err))

        # UserPromptSubmit hook（P5）：与 REPL 同语义——阻断则失败退出，
        # 注入上下文作为本次请求的 system 前缀。置于 display 之前：
        # 被拦截的输入不应显示"Thinking..."
        try:
            from ..hooks.dispatcher import get_hook_dispatcher

            (
                up_blocked,
                up_reason,
                up_context,
            ) = await get_hook_dispatcher().dispatch_user_prompt_submit(prompt, thread_id="ask")
        except Exception as up_err:
            logger.debug("user prompt submit hook failed", error=str(up_err))
            up_blocked, up_reason, up_context = False, "", ""
        if up_blocked:
            err = f"输入被 UserPromptSubmit hook 拦截：{up_reason}"
            if is_stream_json:
                print(json.dumps({"type": "error", "error": err}, ensure_ascii=False))
            elif is_json_mode:
                print(json.dumps({"error": err}, ensure_ascii=False))
            else:
                print(f"Error: {err}")
            raise SystemExit(1)

        if not quiet_visuals:
            display.user_message(prompt)
            display._streamed = False
            display._last_streamed_text = ""
            display.show_thinking()

        # Get tools（默认暴露精炼核心编程工具集 + 已连接的 MCP 工具）
        tools = get_llm_tools()
        litellm_tools = convert_tools_to_litellm(tools)

        from ..llm.prompts import build_system_messages

        messages = build_system_messages() + [{"role": "user", "content": user_msg_content}]
        hook_context = "\n\n".join(part for part in (start_context, up_context) if part)
        if hook_context:
            messages.insert(
                len(messages) - 1,
                {
                    "role": "system",
                    "content": f"以下内容来自 hooks（仅本次有效）：\n\n{hook_context}",
                },
            )

        old_quiet = getattr(display, "_quiet", False)
        display._quiet = quiet_visuals
        try:
            max_tool_rounds = _ask_settings.ask_max_tool_rounds
            rounds = 0
            result_text = ""
            while True:
                response = await llm.chat(
                    messages=messages,
                    tools=litellm_tools,
                    tool_choice="auto",
                )
                u_dict = extract_usage_dict(getattr(response, "usage", None))
                if u_dict:
                    get_cost_tracker().record(_ask_settings.default_model, u_dict)

                message = response.choices[0].message
                tool_calls = getattr(message, "tool_calls", None)
                if not tool_calls:
                    result_text = message.content or ""
                    break

                rounds += 1
                if rounds > max_tool_rounds:
                    result_text = (message.content or "") + (
                        f"\n（工具调用轮数达到上限 {max_tool_rounds}，已停止执行）"
                    )
                    break

                messages.append(
                    {
                        "role": "assistant",
                        "content": message.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.function.name,
                                    "arguments": tc.function.arguments,
                                },
                            }
                            for tc in tool_calls
                        ],
                    }
                )

                for tc in tool_calls:
                    tool_name = tc.function.name
                    tool_args = tc.function.arguments

                    if isinstance(tool_args, str):
                        try:
                            tool_args = json.loads(tool_args)
                        except json.JSONDecodeError as e:
                            logger.warning(
                                f"ask: tool arguments JSON parse failed ({e})",
                                tool_name=tool_name,
                            )
                            tool_args = {"_raw": str(tool_args)[:500]}

                    if is_stream_json:
                        print(
                            json.dumps(
                                {"type": "tool_use", "name": tool_name, "input": tool_args},
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )
                    elif not quiet_visuals:
                        print(f"[Tool] {tool_name}({tool_args})")
                    result = await _execute_ask_tool(tool_name, tool_args)
                    from ..utils.result_clip import clip_tool_result

                    result = clip_tool_result(str(result), spill_to_file=True, tool_name=tool_name)
                    if is_stream_json:
                        print(
                            json.dumps(
                                {"type": "tool_result", "name": tool_name, "preview": result[:400]},
                                ensure_ascii=False,
                            ),
                            flush=True,
                        )

                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})

            if not quiet_visuals:
                last_streamed = getattr(display, "_last_streamed_text", "")
                already_streamed_final = (
                    display._streamed
                    and bool(last_streamed.strip())
                    and last_streamed.strip() == result_text.strip()
                )
                if not already_streamed_final:
                    display.agent_message(result_text)
            return result_text
        except Exception as e:
            logger.error(f"ask failed: {e}", exc_info=debug)
            if debug:
                traceback.print_exc()
            if is_stream_json:
                print(json.dumps({"type": "error", **_error_payload(e)}, ensure_ascii=False))
            elif is_json_mode:
                print(json.dumps(_error_payload(e), ensure_ascii=False))
            else:
                _show_error(e)
            raise SystemExit(1)
        finally:
            display._quiet = old_quiet
            await _cleanup_background()

    result_text = asyncio.run(run_full() if full else run_single())
    if is_stream_json:
        stats = get_cost_tracker().snapshot()
        print(
            json.dumps(
                {
                    "type": "result",
                    "answer": result_text,
                    "usage": {
                        "prompt_tokens": stats.prompt_tokens,
                        "completion_tokens": stats.completion_tokens,
                        "cached_tokens": stats.cached_tokens,
                        "cost_usd": round(stats.total_cost_usd, 6),
                    },
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
    elif is_json_mode:
        print(json.dumps({"answer": result_text}, ensure_ascii=False))


@main.command()
@click.pass_context
def status(ctx):
    """Show current status."""
    from mini_claude.config.settings import settings

    display.console.print(
        Panel.fit(
            f"[bold]Model:[/] {settings.default_model}\n"
            f"[bold]Workspace:[/] {settings.workspace_root}\n"
            f"[bold]Max Sub-Agents:[/] {settings.max_sub_agents}\n"
            f"[bold]Max Iterations:[/] {settings.max_iterations}",
            title="Status",
        )
    )


@main.command()
@click.argument("model", required=False)
@click.pass_context
def model(ctx, model: str):
    """Show model info (switching via CLI is not supported).

    P0-5：此前打印 "Model set to: x" 实则什么都没改，是撒谎。
    与 REPL /model 对齐：只读展示 + 指到 .env。
    """
    from mini_claude.config.settings import settings

    display.console.print(f"[bold]当前模型:[/] {settings.default_model}")
    if model:
        display.console.print(
            f"[yellow]未切换到 {model}：CLI 动态切换未支持（provider/key/token 联动复杂）。[/]"
        )
    display.console.print("[dim]改模型请改 .env 的 DEFAULT_MODEL=... 后重跑[/]")


@main.command()
@click.option("--port", "-p", default=8080, help="Health server port")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.pass_context
def health(ctx, port: int, output_json: bool):
    """Check system health or start health server.

    Without --json flag: prints health status to console.
    With --json flag: outputs JSON to stdout.

    Use --port to specify a different port for the health server.
    """
    import asyncio
    from mini_claude.monitoring.health import check_health

    async def run_check():
        report = await check_health()

        if output_json:
            print(report.to_json())
        else:
            # Rich display
            from rich.panel import Panel

            # Service status
            display.console.print(
                Panel.fit(
                    f"[bold]Status:[/] {report.service.status.value}\n"
                    f"[bold]Uptime:[/] {report.service.to_dict()['uptime_human']}\n"
                    f"[bold]Memory:[/] {report.service.memory_usage_mb:.1f} MB\n"
                    f"[bold]CPU:[/] {report.service.cpu_percent:.1f}%",
                    title="Service",
                )
            )

            # Model status
            model_status_color = "green" if report.model.status == HealthStatus.HEALTHY else "red"
            display.console.print(
                Panel.fit(
                    f"[bold]Status:[/] [{model_status_color}]{report.model.status.value}[/{model_status_color}]\n"
                    f"[bold]Model:[/] {report.model.model_name}\n"
                    f"[bold]Provider:[/] {report.model.provider}"
                    + (
                        f"\n[bold]Response Time:[/] {report.model.response_time_ms:.0f}ms"
                        if report.model.response_time_ms
                        else ""
                    )
                    + (
                        f"\n[bold]Error:[/] {report.model.error_message}"
                        if report.model.error_message
                        else ""
                    ),
                    title="Model",
                )
            )

            # Tools status
            display.console.print(
                Panel.fit(
                    f"[bold]Status:[/] {report.tools.status.value}\n"
                    f"[bold]Available:[/] {report.tools.available_tools}/{report.tools.total_tools}\n"
                    f"[bold]Tools:[/] {', '.join(report.tools.tool_names[:5])}"
                    + (
                        f" (+{len(report.tools.tool_names) - 5} more)"
                        if len(report.tools.tool_names) > 5
                        else ""
                    ),
                    title="Tools",
                )
            )

            # Overall status
            overall_color = (
                "green"
                if report.overall_status() == HealthStatus.HEALTHY
                else "yellow"
                if report.overall_status() == HealthStatus.DEGRADED
                else "red"
            )
            display.console.print(
                f"\n[bold]Overall Status:[/] [{overall_color}]{report.overall_status().value}[/{overall_color}]"
            )

            # P0-2：本地没坏、只是模型钥匙/余额问题时必须明说，
            # 否则新人会把 402 当成安装失败。
            hint = report.model.action_hint()
            if hint:
                from rich.markup import escape

                if (
                    report.service.status == HealthStatus.HEALTHY
                    and report.tools.status == HealthStatus.HEALTHY
                ):
                    display.console.print(
                        "[yellow]本地服务与工具正常，只是模型调不通，装得没问题。[/]"
                    )
                display.console.print(f"[yellow]下一步：{escape(hint)}[/]")
                display.console.print("[dim]详查跑 mini-claude doctor[/]")

        return report

    # Import HealthStatus for display
    from mini_claude.monitoring.health import HealthStatus

    report = asyncio.run(run_check())

    # 与 health_handler 的 200/503 约定保持一致：非 HEALTHY 即失败。
    # 否则脚本/CI 拿到 unhealthy 的退出码 0，会当成系统正常。
    if report.overall_status() != HealthStatus.HEALTHY:
        raise SystemExit(1)


@main.command()
@click.pass_context
def doctor(ctx):
    """P0-2：新人自查钥匙/网络/工作区，不打真 LLM，不花钱。

    只查 presence（key 是否填了），绝不打印 key 明文。
    诊断命令永远 exit 0，问题看面板逐项修。
    """
    import os
    from pathlib import Path
    from rich.panel import Panel
    from rich.table import Table

    from mini_claude.config.settings import settings

    rows = []

    def _present(value) -> bool:
        return bool(value and str(value).strip())

    # 1. 模型与钥匙（只判有无）
    provider = settings.get_model_provider()
    rows.append(("默认模型", settings.default_model, True))
    rows.append(("Provider", str(getattr(provider, "value", provider)), True))
    has_key = any(
        [
            _present(settings.openai_api_key),
            _present(settings.anthropic_api_key),
            _present(settings.google_api_key),
        ]
    )
    rows.append(("API Key 已填", "是" if has_key else "否（.env 里填一个）", has_key))
    rows.append(
        ("Base URL", settings.openai_base_url or "默认官方", True),
    )

    # 2. 工作区与会话库
    ws = Path(settings.workspace_root)
    ws_ok = ws.exists()
    rows.append(("工作区存在", str(ws) if ws_ok else f"{ws} 不存在", ws_ok))
    try:
        writable = ws.exists() and os.access(ws, os.W_OK)
    except Exception:
        writable = False
    rows.append(("工作区可写", "是" if writable else "否", writable))
    try:
        db_parent = Path(settings.session_db_path).parent
        db_parent.mkdir(parents=True, exist_ok=True)
        rows.append(("会话库目录可写", str(db_parent), True))
    except Exception as e:
        rows.append(("会话库目录可写", f"否：{type(e).__name__}", False))

    # 3. 工具与可选依赖（只判 import，不跑网络）
    from mini_claude.tools import tool_registry

    tools = tool_registry.list_tools()
    rows.append(
        (
            f"工具注册 {len(tools)} 个",
            ", ".join(tools[:5]) + ("…" if len(tools) > 5 else ""),
            len(tools) > 0,
        )
    )

    def _has(mod: str) -> bool:
        try:
            __import__(mod)
            return True
        except ImportError:
            return False

    rows.append(("搜索依赖 ddgs", "已装" if _has("ddgs") else "未装→ pip install -e .[web]", True))
    rows.append(
        (
            "追踪依赖 otel",
            "已装" if _has("opentelemetry.trace") else "未装→ pip install -e .[tracing]",
            True,
        )
    )
    rows.append(
        ("服务依赖 aiohttp", "已装" if _has("aiohttp") else "未装→ pip install -e .[server]", True)
    )
    rows.append(
        (
            "向量依赖",
            "已装(chromadb/faiss)"
            if (_has("chromadb") or _has("faiss"))
            else "未装→ pip install -e .[vector]（可选）",
            True,
        )
    )

    table = Table(title="Doctor")
    table.add_column("检查项", style="cyan")
    table.add_column("结果", style="green")
    table.add_column("状态", style="bold")
    for name, result, ok in rows:
        table.add_row(name, str(result), "[green]OK[/]" if ok else "[red]修[/]")
    display.console.print(table)
    display.console.print(
        Panel.fit(
            "下一步：\n"
            "1. Key 没填 → 复制 .env.example 为 .env 填一个\n"
            "2. 欠费/401 → 按 health 的 action_hint 修\n"
            "3. 工作区不对 → mini-claude --workspace <dir> status",
            title="Next",
        )
    )


@main.command()
@click.option("--port", "-p", default=8080, help="Health server port")
@click.pass_context
def serve_health(ctx, port: int):
    """Start health check HTTP server.

    Provides endpoints:
    - /health - Full health check
    - /ready - Readiness probe (Kubernetes)
    - /live - Liveness probe (Kubernetes)
    """
    import asyncio
    from mini_claude.monitoring.health import run_health_server

    display.console.print(f"[dim]Starting health server on port {port}...[/]")
    try:
        asyncio.run(run_health_server(port=port, run=True))
    except RuntimeError as e:
        # P0-1：缺 aiohttp 时给安装指引，不打 traceback。
        display.show_error(str(e))
        raise SystemExit(1)


@main.command()
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.pass_context
def metrics(ctx, output_json: bool):
    """Show Prometheus metrics.

    Displays all collected metrics including:
    - Request counts (total, success, failed)
    - Request latency distribution
    - Token usage
    - Tool call statistics
    """
    from mini_claude.monitoring.metrics import get_metrics, get_metrics_summary
    from rich.table import Table
    from rich.panel import Panel

    if output_json:
        # Output raw Prometheus format
        print(get_metrics())
    else:
        # Display human-readable summary
        summary = get_metrics_summary()

        # Requests table
        requests_table = Table(title="Request Metrics")
        requests_table.add_column("Metric", style="cyan")
        requests_table.add_column("Value", style="green")

        requests = summary["requests"]
        requests_table.add_row("Total", str(requests["total"]))
        requests_table.add_row("Success", str(requests["success"]))
        requests_table.add_row("Failed", str(requests["failed"]))
        requests_table.add_row("Active", str(requests["active"]))
        requests_table.add_row("Success Rate", f"{requests['success_rate']:.1f}%")

        display.console.print(requests_table)

        # Tokens table
        tokens_table = Table(title="Token Usage")
        tokens_table.add_column("Type", style="cyan")
        tokens_table.add_column("Count", style="green")

        tokens = summary["tokens"]
        tokens_table.add_row("Input", str(tokens["input"]))
        tokens_table.add_row("Output", str(tokens["output"]))
        tokens_table.add_row("Total", str(tokens["total"]))

        display.console.print(tokens_table)

        # Tools table
        tools_table = Table(title="Tool Calls")
        tools_table.add_column("Tool", style="cyan")
        tools_table.add_column("Success", style="green")
        tools_table.add_column("Failure", style="red")

        tools = summary["tools"]
        all_tools = set(tools["success"].keys()) | set(tools["failure"].keys())
        for tool_name in sorted(all_tools):
            success_count = tools["success"].get(tool_name, 0)
            failure_count = tools["failure"].get(tool_name, 0)
            tools_table.add_row(tool_name, str(success_count), str(failure_count))

        if all_tools:
            display.console.print(tools_table)
        else:
            display.console.print("[dim]No tool calls recorded[/]")

        # Performance
        perf = summary["performance"]
        display.console.print(
            Panel.fit(
                f"[bold]Avg Duration:[/] {perf['avg_duration_seconds']}s\n"
                f"[bold]Total Duration:[/] {perf['total_duration_seconds']}s\n"
                f"[bold]Uptime:[/] {summary['uptime_seconds']:.1f}s",
                title="Performance",
            )
        )


@main.command()
@click.option("--port", "-p", default=9090, help="Metrics server port (default: 9090)")
@click.pass_context
def serve_metrics(ctx, port: int):
    """Start Prometheus metrics HTTP server.

    Exposes /metrics endpoint for Prometheus scraping.
    Default port is 9090 (Prometheus convention).
    """
    from mini_claude.monitoring.metrics import run_metrics_server_sync

    display.console.print(f"[dim]Starting Prometheus metrics server on port {port}...[/]")
    display.console.print(f"[dim]Metrics available at http://localhost:{port}/metrics[/]")
    run_metrics_server_sync(port=port)


@main.command()
@click.argument("tool_name", required=False)
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.pass_context
def tool_deps(ctx, tool_name: Optional[str], output_json: bool):
    """Show tool dependency graph.

    Without tool_name: shows the entire dependency graph.
    With tool_name: shows dependencies for that specific tool.

    Examples:
        mini-claude tool-deps              # Show all dependencies
        mini-claude tool-deps edit_file    # Show edit_file dependencies
        mini-claude tool-deps --json       # JSON output
    """
    from mini_claude.tools import tool_registry, get_dependency_graph
    from rich.table import Table
    from rich.panel import Panel
    from rich.tree import Tree
    import json

    graph = get_dependency_graph()

    # ISSUE-021：存在性检查必须在 --json 分支之前——原来 --json 先调
    # get_dependency_info，不存在的工具直接抛未捕获 ValueError。
    if tool_name and not tool_registry.get(tool_name):
        if output_json:
            print(json.dumps({"error": f"Tool '{tool_name}' not found"}))
        else:
            display.console.print(f"[red]Error: Tool '{tool_name}' not found[/]")
        raise SystemExit(1)

    if output_json:
        if tool_name:
            info = tool_registry.get_dependency_info(tool_name)
        else:
            info = graph.to_dict()
        print(json.dumps(info, indent=2))
        return

    if tool_name:
        # Show specific tool dependencies
        tool = tool_registry.get(tool_name)
        if not tool:
            display.console.print(f"[red]Error: Tool '{tool_name}' not found[/]")
            raise SystemExit(1)

        info = tool_registry.get_dependency_info(tool_name)
        available, missing_required, missing_optional = info["available"]

        # Dependencies panel
        deps_text = ""
        if info["dependencies"]:
            deps_text = "\n".join(f"  - {d}" for d in info["dependencies"])
        else:
            deps_text = "  (no direct dependencies)"

        # Dependents panel
        dependents_text = ""
        if info["dependents"]:
            dependents_text = "\n".join(f"  - {d}" for d in info["dependents"])
        else:
            dependents_text = "  (no dependents)"

        # All dependencies (transitive)
        all_deps_text = ""
        if info["all_dependencies"]:
            all_deps_text = "\n".join(f"  - {d}" for d in sorted(info["all_dependencies"]))
        else:
            all_deps_text = "  (no transitive dependencies)"

        display.console.print(
            Panel.fit(
                f"[bold]Direct Dependencies:[/]\n{deps_text}\n\n"
                f"[bold]All Dependencies (transitive):[/]\n{all_deps_text}\n\n"
                f"[bold]Dependents:[/]\n{dependents_text}",
                title=f"Tool: {tool_name}",
            )
        )

        # Availability status
        if available:
            display.console.print("[green]All required dependencies available[/]")
        else:
            display.console.print(f"[red]Missing required: {missing_required}[/]")

        if missing_optional:
            display.console.print(f"[yellow]Missing optional: {missing_optional}[/]")

    else:
        # Show entire dependency graph
        display.console.print(
            Panel.fit(
                f"[bold]Total Tools with Dependencies:[/] {len(graph._dependencies)}\n"
                f"[bold]Registered Tools:[/] {len(tool_registry._tools)}",
                title="Tool Dependency Graph",
            )
        )

        # Build tree visualization
        tree = Tree("[bold]Dependencies[/]")

        for tool, deps in sorted(graph._dependencies.items()):
            tool_node = tree.add(f"[cyan]{tool}[/]")
            for dep in deps:
                for d in dep.depends_on:
                    status = (
                        "[green]available[/]" if d in tool_registry._tools else "[red]missing[/]"
                    )
                    optional_marker = "[dim](optional)[/]" if dep.optional else ""
                    tool_node.add(f"{d} [{status}] {optional_marker}")

        display.console.print(tree)

        # Show dependents
        display.console.print("\n[bold]Dependents (reverse view):[/]")
        dependents_table = Table()
        dependents_table.add_column("Tool", style="cyan")
        dependents_table.add_column("Required By", style="green")

        for tool in sorted(tool_registry._tools.keys()):
            dependents = graph.get_dependents(tool)
            if dependents:
                dependents_table.add_row(tool, ", ".join(dependents))

        if dependents_table.rows:
            display.console.print(dependents_table)
        else:
            display.console.print("[dim]No dependents[/]")


@main.command()
@click.option("--limit", "-n", default=10, help="Number of traces to show")
@click.option("--trace-id", "-t", default=None, help="Filter by trace ID")
@click.option("--tree", "show_tree", is_flag=True, help="Show as tree structure")
@click.option("--json", "output_json", is_flag=True, help="Output as JSON")
@click.option("--enable", is_flag=True, help="Enable tracing for current session")
@click.pass_context
def trace(
    ctx, limit: int, trace_id: Optional[str], show_tree: bool, output_json: bool, enable: bool
):
    """Show recent OpenTelemetry traces.

    Displays trace spans from recent agent executions including:
    - Agent node execution (think, plan, act, observe, reflect)
    - Tool calls with parameters and duration
    - LLM calls with model and token usage

    Examples:
        mini-claude trace                    # Show last 10 traces
        mini-claude trace -n 20              # Show last 20 traces
        mini-claude trace -t <trace_id>      # Show specific trace
        mini-claude trace --tree             # Show as tree
        mini-claude trace --enable           # Enable tracing
        mini-claude trace --json             # JSON output
    """
    from mini_claude.monitoring.tracing import (
        get_tracing_manager,
        get_recent_traces,
        get_trace_tree,
    )
    from mini_claude.config.settings import settings
    from rich.table import Table
    from rich.tree import Tree as RichTree

    # Handle enable flag
    if enable:
        manager = get_tracing_manager()
        if not manager.enabled:
            success = manager.setup(
                service_name=settings.tracing_service_name,
                exporter_type=settings.tracing_exporter,
            )
            if success:
                display.console.print("[green]Tracing enabled[/]")
            else:
                display.console.print(
                    "[red]Failed to enable tracing. Check OpenTelemetry installation.[/]"
                )
        else:
            display.console.print("[dim]Tracing already enabled[/]")
        return

    # Handle tree view
    if show_tree:
        tree_data = get_trace_tree(trace_id)

        if "error" in tree_data:
            display.console.print(f"[yellow]{tree_data['error']}[/]")
            return

        if output_json:
            import json

            print(json.dumps(tree_data, indent=2))
            return

        def build_tree(data: dict, parent: RichTree) -> None:
            for span in data.get("spans", []):
                status_color = (
                    "green"
                    if span["status"] == "OK"
                    else "red"
                    if span["status"] == "ERROR"
                    else "dim"
                )
                node = parent.add(
                    f"[cyan]{span['name']}[/] [{status_color}]{span['status']}[/{status_color}] ({span['duration_ms']:.1f}ms)"
                )
                for child in span.get("children", []):
                    build_tree({"spans": [child]}, node)

        root = RichTree(f"[bold]Trace: {tree_data['trace_id']}[/]")
        build_tree(tree_data, root)
        display.console.print(root)
        return

    # Get traces
    traces = get_recent_traces(limit)

    if trace_id:
        traces = [t for t in traces if t["trace_id"] == trace_id]

    if not traces:
        display.console.print("[dim]No traces available. Run some commands first.[/]")
        display.console.print(
            "[dim]Tip: Enable tracing with 'mini-claude trace --enable' or set TRACING_ENABLED=true[/]"
        )
        return

    if output_json:
        import json

        print(json.dumps(traces, indent=2))
        return

    # Display as table
    table = Table(title="Recent Traces")
    table.add_column("Trace ID", style="dim", max_width=16)
    table.add_column("Span", style="cyan")
    table.add_column("Duration", style="green")
    table.add_column("Status", style="bold")
    table.add_column("Attributes", style="dim", max_width=30)

    for t in traces:
        trace_id_short = t["trace_id"][:16] if t["trace_id"] else "N/A"
        status = t["status"]
        status_color = "green" if status == "OK" else "red" if status == "ERROR" else "yellow"

        # Format attributes
        attrs = t.get("attributes", {})
        attrs_str = ", ".join(f"{k}={v}" for k, v in list(attrs.items())[:3])
        if len(attrs) > 3:
            attrs_str += "..."

        table.add_row(
            trace_id_short,
            t["name"],
            f"{t['duration_ms']:.1f}ms",
            f"[{status_color}]{status}[/{status_color}]",
            attrs_str[:30] if attrs_str else "-",
        )

    display.console.print(table)

    # Show tracing status
    manager = get_tracing_manager()
    status = "enabled" if manager.enabled else "disabled"
    status_color = "green" if manager.enabled else "yellow"
    display.console.print(
        f"\n[dim]Tracing: [{status_color}]{status}[/{status_color}] | Exporter: {settings.tracing_exporter}[/]"
    )


if __name__ == "__main__":
    main()
