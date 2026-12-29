"""Command execution tools."""

import asyncio
import locale
import os
import tempfile
import uuid
from typing import Any, Dict, List, Optional, Tuple

from .base import BaseTool, register_tool
from ..utils.logger import get_logger
from ..utils.safety import classify_command_safety

logger = get_logger("mini_claude.tools.bash")

# Track background processes for cleanup
_background_processes: Dict[str, asyncio.subprocess.Process] = {}
# P4-2：后台任务输出重定向文件（替代 PIPE——PIPE 写满会卡死子进程）
_background_outputs: Dict[str, str] = {}


def _cleanup_finished_processes() -> None:
    """Remove finished processes from tracking dict and consume their pipes."""
    finished = [tid for tid, proc in _background_processes.items() if proc.returncode is not None]
    for tid in finished:
        _background_processes.pop(tid, None)


async def cleanup_all_background_processes() -> None:
    """Kill and clean up all tracked background processes."""
    for tid, proc in list(_background_processes.items()):
        if proc.returncode is None:
            try:
                proc.kill()
                await proc.wait()
            except ProcessLookupError:
                pass
    _background_processes.clear()


# ---- 会话级 cwd 持久化（收敛批次③D） ----
# 诚实边界：持久的是**工作目录**（cd 跨调用生效），env 变量不持久
# （本体的 shell snapshot 机制未做）。实现为"cd 前缀 + 哨兵捕获"而非
# 持久进程：每条命令在会话 cwd 里起跑，结束后取回最终 cwd。
_session_cwd: Optional[str] = None
_CWD_SENTINEL = "__MC_CWD__"

# ---- 会话级 env 持久化（收敛批次④A） ----
# 只捕获**显式** `export K=V`（POSIX）/ `set K=V`（cmd）——脚本/子进程里
# 的 export 对会话不可见（诚实边界，与 cwd 同级）。注入顺序：先 env 后 cd。
_session_env: Dict[str, str] = {}


def get_session_env() -> Dict[str, str]:
    return dict(_session_env)


def set_session_env(env: Dict[str, str]) -> None:
    global _session_env
    _session_env = dict(env or {})


def reset_session_env() -> None:
    _session_env.clear()


def _parse_env_assignments(command: str) -> Dict[str, str]:
    """从命令里解析显式的 export K=V / set K=V 赋值（尽力而为）。

    只认单行内的直接赋值：POSIX `export K=V [K2=V2 ...]`（shlex 分词，
    引号内空格保留）；cmd `set K=V...`（行内其余部分整体为值，剥一层引号）。
    """
    import re
    import shlex

    out: Dict[str, str] = {}
    name_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

    if os.name != "nt":
        for line in command.splitlines():
            stripped = line.strip()
            if not stripped.startswith("export "):
                continue
            try:
                tokens = shlex.split(stripped)[1:]
            except ValueError:
                continue
            for token in tokens:
                if "=" in token:
                    key, _, value = token.partition("=")
                    if name_re.match(key):
                        out[key] = value
    else:
        for line in command.splitlines():
            m = re.match(r'^\s*set\s+"?([A-Za-z_][A-Za-z0-9_]*)=(.*)"?$', line, re.IGNORECASE)
            if m:
                key, value = m.group(1), m.group(2).strip()
                if value.endswith('"'):
                    value = value[:-1]
                if name_re.match(key):
                    out[key] = value
    return out


def get_session_cwd() -> Optional[str]:
    return _session_cwd


def set_session_cwd(path: Optional[str]) -> None:
    global _session_cwd
    _session_cwd = path


def _cd_prefix() -> str:
    """回到会话 cwd 的命令前缀（cmd 用 /d 跨盘；sh 用引号）。"""
    if not _session_cwd:
        return ""
    if os.name == "nt":
        return f'cd /d "{_session_cwd}" & '
    return f'cd "{_session_cwd}" && '


def _resolve_initial_cwd() -> Optional[str]:
    """会话尚无显式 cd 记录时，默认在 settings.workspace_root 起跑，与文件工具和 <env> 对齐。"""
    if _session_cwd:
        return None
    from ..config.settings import settings

    ws = getattr(settings, "workspace_root", None)
    if ws and os.path.isdir(ws):
        return ws
    return None


def _wrap_cwd_capture(command: str, token: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """命令后追加取 cwd 与保留真实退出码的收尾命令。

    平台分治（踩过的坑）：
    - Windows：
      1) 不能用 `%CD%` 或 `%ERRORLEVEL%`——它们在整行解析期展开；
      2) 仅追加 `& cd>"..."` 会把原命令退出码覆盖成 0（哪怕命令报错/不存在）；
      改为 `call echo ^%ERRORLEVEL^%>"<rc>" & cd>"<cwd>"` 在执行期捕获真实退出码和 cwd，
      并按每次调用独立 token 命名临时文件，避免并发命令互踩。
    - POSIX：先保存 `_mc_rc=$?`，打印哨兵 cwd，再 `exit $_mc_rc` 精确保留退出码。
    """
    if os.name == "nt":
        tag = token or f"{os.getpid()}_{uuid.uuid4().hex[:10]}"
        base = os.path.join(tempfile.gettempdir(), f"mini_claude_cwd_{tag}")
        cwd_file = f"{base}.cwd"
        rc_file = f"{base}.rc"
        return f'{command} & call echo ^%ERRORLEVEL^%>"{rc_file}" & cd>"{cwd_file}"', base
    return f"{command}; _mc_rc=$?; echo {_CWD_SENTINEL}$PWD; exit $_mc_rc", None


_CJK_ENCODINGS = frozenset(
    {
        "cp936",
        "gbk",
        "gb18030",
        "gb2312",
        "cp950",
        "big5",
        "cp932",
        "shift-jis",
        "shift_jis",
        "cp949",
        "euc-kr",
    }
)


def _norm_enc(enc: Optional[str]) -> str:
    return (enc or "").strip().lower().replace("_", "-")


def _fallback_encodings() -> List[str]:
    """返回非 UTF-8 时的本地回退编码顺序。

    - 中文/东亚系统代码页（如 cp936）排最前；
    - 英文 Windows（preferred=cp1252）等单字节代码页不能排在 gb18030 之前，
      否则几乎所有 GBK 字节都会被 cp1252 无报错解成 Latin-1 乱码（Çý¶¯Æ÷）。
    """
    candidates: List[str] = []
    seen = set()

    def _add(enc: Optional[str]) -> None:
        norm = _norm_enc(enc)
        if not norm or norm in ("utf-8", "utf8", "utf-8-sig") or norm in seen:
            return
        seen.add(norm)
        candidates.append(enc)

    pref = locale.getpreferredencoding(False)
    if _norm_enc(pref) in _CJK_ENCODINGS:
        _add(pref)
        _add("gb18030")
        _add("gbk")
    else:
        _add("gb18030")
        _add("gbk")
        _add(pref)
    if os.name == "nt":
        _add("mbcs")
    return candidates


def _try_strict_decode_candidates(data: bytes, candidates: List[str]) -> Optional[str]:
    """按优先级尝试严格解码；在非 CJK 区域下，仅当结果确实含 CJK 字符时才优先采信 gb18030/gbk。"""
    pref_norm = _norm_enc(locale.getpreferredencoding(False))
    pref_is_cjk = pref_norm in _CJK_ENCODINGS
    cjk_fallback: Optional[str] = None
    for enc in candidates:
        try:
            decoded = data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        enc_norm = _norm_enc(enc)
        if not pref_is_cjk and enc_norm in ("gb18030", "gbk"):
            if any("\u4e00" <= ch <= "\u9fff" for ch in decoded):
                return decoded
            if cjk_fallback is None:
                cjk_fallback = decoded
            continue
        return decoded
    return cjk_fallback


def _decode_single_chunk(data: bytes, candidates: List[str]) -> str:
    """对单个字节块按严格 UTF-8 → 严格本地编码 → 最小替换符回退解码。"""
    if not data:
        return ""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass
    strict_hit = _try_strict_decode_candidates(data, candidates)
    if strict_hit is not None:
        return strict_hit
    utf8_text = data.decode("utf-8", errors="replace")
    best_text = utf8_text
    best_bad = utf8_text.count("\ufffd")
    for enc in candidates:
        try:
            cand_text = data.decode(enc, errors="replace")
        except LookupError:
            continue
        cand_bad = cand_text.count("\ufffd")
        if cand_bad < best_bad:
            best_text = cand_text
            best_bad = cand_bad
    return best_text


def decode_subprocess_output(data: bytes, *, may_start_mid_char: bool = False) -> str:
    """解码子进程字节输出：严格 UTF-8 优先，失败自动回退 GBK/系统编码。

    解决 Windows `cmd.exe`（`dir`、报错信息、中文文件名等）默认输出 GBK 却被写死 UTF-8
    解码成乱码的问题，同时保证纯 UTF-8 输出（Python/Git/pytest）零损耗透传。
    """
    if not data:
        return ""

    utf8_data = data
    if may_start_mid_char:
        # 尾部切片读取（如 task_output tail_bytes）可能落在多字节 UTF-8 字符中间，
        # 跳过最多 3 个孤立续字节（0x80..0xBF）再试严格 UTF-8，避免合法 UTF-8 误回退 GBK。
        skip = 0
        while skip < 3 and skip < len(utf8_data) and 0x80 <= utf8_data[skip] <= 0xBF:
            skip += 1
        utf8_data = utf8_data[skip:]

    try:
        return utf8_data.decode("utf-8")
    except UnicodeDecodeError:
        pass

    candidates = _fallback_encodings()
    strict_hit = _try_strict_decode_candidates(data, candidates)
    if strict_hit is not None:
        return strict_hit

    # 混合编码或含二进制噪点时逐行解码
    lines = data.splitlines(keepends=True)
    if len(lines) > 1:
        return "".join(_decode_single_chunk(line, candidates) for line in lines)
    return _decode_single_chunk(data, candidates)


def _decode_windows_path_bytes(raw: bytes) -> Optional[str]:
    """解码 Windows cmd `cd > file` 写出的路径字节（优先命中真实存在的目录，兼容中文路径）。"""
    if not raw:
        return None
    utf8_val: Optional[str] = None
    try:
        utf8_val = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        pass
    if utf8_val and os.path.isdir(utf8_val):
        return utf8_val
    for enc in _fallback_encodings():
        try:
            cand = raw.decode(enc).strip()
        except (UnicodeDecodeError, LookupError):
            continue
        if cand and os.path.isdir(cand):
            return cand
    return decode_subprocess_output(raw).strip() or None


def _read_cwd_and_rc_files(base: Optional[str]) -> Tuple[Optional[str], Optional[int]]:
    """读取并删除 Windows 侧的 cwd 与退出码临时文件（尽力而为）。"""
    if not base:
        return None, None
    cwd_file = f"{base}.cwd"
    rc_file = f"{base}.rc"
    cwd_val: Optional[str] = None
    rc_val: Optional[int] = None
    try:
        with open(cwd_file, "rb") as f:
            cwd_val = _decode_windows_path_bytes(f.read())
        os.remove(cwd_file)
    except OSError:
        pass
    try:
        with open(rc_file, "rb") as f:
            raw_rc = decode_subprocess_output(f.read()).strip()
        os.remove(rc_file)
        if raw_rc:
            rc_val = int(raw_rc)
    except (OSError, ValueError):
        pass
    return cwd_val, rc_val


def _extract_cwd(output: str) -> Optional[str]:
    """从输出末尾解析哨兵行；没有（超时被杀等）返回 None（cwd 不变）。"""
    cwd = None
    lines = output.splitlines()
    keep: List[str] = []
    for line in lines:
        if line.startswith(_CWD_SENTINEL):
            candidate = line[len(_CWD_SENTINEL) :].strip()
            if candidate:
                cwd = candidate
            continue  # 哨兵行从输出剔除
        keep.append(line)
    if cwd is not None:
        set_session_cwd(cwd)
        return "\n".join(keep)
    return None


class RunCommandTool(BaseTool):
    """Execute a shell command."""

    @property
    def name(self) -> str:
        return "run_command"

    @property
    def description(self) -> str:
        return (
            "[LAST RESORT] Execute a shell command. Only use when no other tool is "
            "suitable. Prefer read_file, write_file, edit_file, list_dir, "
            "search_files for file operations. The working directory and explicit "
            "export/set environment variables persist across calls."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to execute",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Timeout in seconds (default: 120, max: 600)",
                },
            },
            "required": ["command"],
        }

    @property
    def examples(self) -> list:
        return [
            {
                "description": "List files with details (prefer list_dir tool instead)",
                "input": {"command": "ls -la"},
                "expected_output": "Exit code: 0\ntotal 24\ndrwxr-xr-x 2 user user 4096...",
            },
            {
                "description": "Run Python script",
                "input": {"command": "python script.py", "timeout": 120},
                "expected_output": "Exit code: 0\nScript output here...",
            },
            {
                "description": "Check git status",
                "input": {"command": "git status"},
                "expected_output": "Exit code: 0\nOn branch main\nnothing to commit...",
            },
        ]

    async def execute(self, command: str, timeout: int = 120) -> str:
        timeout = max(1, min(int(timeout), 600))
        # 分级安全校验：blocked 硬拒；safe 直通；confirm 仅在权限系统已显式放行时执行
        level, reason = classify_command_safety(command)
        if level == "blocked":
            return f"Error: {reason}"
        if level == "confirm":
            from ..permissions.manager import get_permission_manager

            if not get_permission_manager().is_command_approved(self.name, command):
                return f"Error: {reason}"

        # 收敛批次③D：会话 cwd 前缀 + 结束后取最终工作目录
        # 收敛批次④A：显式 export/set 记进会话 env，经子进程 env 注入——
        # 不能用 set 前缀：cmd 的 %VAR% 在整行解析期展开，同行 set 完拿不到
        _session_env.update(_parse_env_assignments(command))
        initial_cwd = _resolve_initial_cwd()
        command = _cd_prefix() + command
        command, capture_base = _wrap_cwd_capture(command)

        try:
            process = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=initial_cwd,
                env={**os.environ, **_session_env},
            )

            try:
                stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                process.kill()
                _read_cwd_and_rc_files(capture_base)
                return f"Error: Command timed out after {timeout} seconds"
            except asyncio.CancelledError:
                try:
                    process.kill()
                    await process.wait()
                except Exception:
                    pass
                _read_cwd_and_rc_files(capture_base)
                raise

            output = []
            if stdout:
                output.append(decode_subprocess_output(stdout))
            if stderr:
                output.append(f"STDERR:\n{decode_subprocess_output(stderr)}")

            result = "\n".join(output) or "(no output)"
            exit_code = process.returncode
            if os.name == "nt":
                # Windows：cwd 与真实退出码经临时文件回传，避免末尾 cd 覆盖原命令退出码
                new_cwd, captured_rc = _read_cwd_and_rc_files(capture_base)
                if new_cwd:
                    set_session_cwd(new_cwd)
                if captured_rc is not None:
                    exit_code = captured_rc
            else:
                stripped = _extract_cwd(result)
                if stripped is not None:
                    result = stripped
            return f"Exit code: {exit_code}\n{result}"

        except Exception as e:
            return f"Error executing command: {type(e).__name__}"


class RunBackgroundTool(BaseTool):
    """Execute a command in the background."""

    @property
    def name(self) -> str:
        return "run_background"

    @property
    def description(self) -> str:
        return "Execute a command in the background and return a task ID"

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to execute in background",
                },
            },
            "required": ["command"],
        }

    async def execute(self, command: str) -> str:
        # 分级安全校验：blocked 硬拒；safe 直通；confirm 仅在权限系统已显式放行时执行
        level, reason = classify_command_safety(command)
        if level == "blocked":
            return f"Error: {reason}"
        if level == "confirm":
            from ..permissions.manager import get_permission_manager

            if not get_permission_manager().is_command_approved(self.name, command):
                return f"Error: {reason}"

        # 收敛批次③D：后台命令同样从会话 cwd 起跑（不捕获——进程长驻）
        # 收敛批次④A：显式 export/set 记进会话 env，经子进程 env 注入——
        # 不能用 set 前缀：cmd 的 %VAR% 在整行解析期展开，同行 set 完拿不到
        _session_env.update(_parse_env_assignments(command))
        initial_cwd = _resolve_initial_cwd()
        command = _cd_prefix() + command

        try:
            # P4-2：输出重定向到文件。PIPE 写满会卡死子进程（无人消费），
            # 文件输出同时让 task_output 可以随时读（对齐 BashOutput）。
            task_id = f"task_{len(_background_processes) + 1}_{os.getpid()}"
            out_path = os.path.join(tempfile.gettempdir(), f"mini_claude_{task_id}.out")
            out_fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            env = dict(os.environ)
            env.update(
                {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8:replace", "PYTHONUNBUFFERED": "1"}
            )
            env.update(_session_env)

            process = await asyncio.create_subprocess_shell(
                command,
                stdout=out_fd,
                stderr=asyncio.subprocess.STDOUT,
                cwd=initial_cwd,
                env=env,
            )
            os.close(out_fd)

            # Track process for cleanup
            _background_processes[task_id] = process
            _background_outputs[task_id] = out_path

            # Clean up finished processes
            _cleanup_finished_processes()

            return (
                f"Started background task: {task_id}\nPID: {process.pid}\nOutput file: {out_path}"
            )

        except Exception as e:
            # ISSUE-012 #6：与 RunCommandTool:119 对齐，只报类型名，不回显内部详情。
            return f"Error starting background task: {type(e).__name__}"


def get_background_process_count() -> int:
    """Return the number of tracked background processes."""
    _cleanup_finished_processes()
    return len(_background_processes)


class TaskOutputTool(BaseTool):
    """Read output of a background task (P4-2, 对齐 BashOutput)."""

    @property
    def name(self) -> str:
        return "task_output"

    @property
    def description(self) -> str:
        return (
            "Read the current output of a background task started by run_background. "
            "Use task_id from run_background's result. Pass wait_seconds (e.g. 15-30) "
            "to wait for the task to finish instead of polling repeatedly. Unknown ids list available ones."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Background task id"},
                "tail_bytes": {
                    "type": "integer",
                    "description": "Only read the last N bytes (default 4000)",
                    "default": 4000,
                },
                "wait_seconds": {
                    "type": "integer",
                    "description": (
                        "Optional seconds to wait for completion before reading output "
                        "(0 = return immediately, max 60). Prefer e.g. 15-30 for builds/tests."
                    ),
                    "default": 0,
                },
            },
            "required": ["task_id"],
        }

    async def execute(self, task_id: str, tail_bytes: int = 4000, wait_seconds: int = 0) -> str:
        out_path = _background_outputs.get(task_id)
        proc = _background_processes.get(task_id)
        if out_path is None:
            available = ", ".join(_background_outputs) or "(none)"
            return f"Error: 未知后台任务 {task_id!r}。可用任务: {available}"

        wait_sec = max(0, min(int(wait_seconds or 0), 60))
        if wait_sec > 0 and proc is not None and proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=wait_sec)
            except asyncio.TimeoutError:
                pass

        try:
            with open(out_path, "rb") as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                start_pos = max(0, size - max(int(tail_bytes), 100))
                f.seek(start_pos)
                data = f.read()
        except OSError as e:
            return f"Error: 读取输出文件失败：{type(e).__name__}: {e}"

        text = decode_subprocess_output(data, may_start_mid_char=(start_pos > 0))
        running = proc is not None and proc.returncode is None
        header = (
            f"Task {task_id} status: running"
            if running
            else f"Task {task_id} status: finished, Exit code: {proc.returncode if proc else '?'}"
        )
        body = text or "(尚无输出)"
        return f"{header}\n{body}"


class TaskKillTool(BaseTool):
    """Terminate a background task (P4-2, 对齐 KillShell)."""

    @property
    def name(self) -> str:
        return "task_kill"

    @property
    def description(self) -> str:
        return "Kill a background task started by run_background. Use its task_id."

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {"task_id": {"type": "string", "description": "Background task id"}},
            "required": ["task_id"],
        }

    async def execute(self, task_id: str) -> str:
        proc = _background_processes.get(task_id)
        if proc is None:
            available = ", ".join(_background_processes) or "(none)"
            return f"Error: 未知后台任务 {task_id!r}。可用任务: {available}"
        if proc.returncode is not None:
            return f"Task {task_id} 已结束（exit code {proc.returncode}）"
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        except Exception as e:
            return f"Error: 终止失败：{type(e).__name__}: {e}"
        logger.info("background task killed", task_id=task_id)
        return f"Task {task_id} 已终止。"


# Register command tools


# Register command tools
register_tool(RunCommandTool())
register_tool(RunBackgroundTool())
register_tool(TaskOutputTool())
register_tool(TaskKillTool())
