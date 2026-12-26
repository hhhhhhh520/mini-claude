"""File operation tools with file locking for parallel agent support."""

import asyncio
import fnmatch
import os
import re
import tempfile
import contextvars
from pathlib import PurePosixPath
from typing import Dict, Any, List, Optional, Tuple

from .base import BaseTool, register_tool
from ..utils.file_lock import file_lock_manager
from ..utils.safety import (
    PathConfirmationRequired,
    SafetyChecker,
)

# 搜索工具默认剪枝的高噪音目录（防止阻塞事件循环及污染搜索结果）
DEFAULT_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        ".venv",
        "venv",
        "env",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".tox",
        ".nox",
        ".eggs",
        "dist",
        "build",
        ".next",
        ".nuxt",
        "target",
    }
)


def _matches_glob(rel_posix: str, filename: str, pattern: str) -> bool:
    """跨平台递归友好的 glob 匹配：
    - 纯文件名模式（如 '*.py'、'*'）在任意层级按文件名匹配；
    - 带路径模式（如 '**/*.py'、'src/**/*.py'）兼容根目录与任意嵌套子目录。
    """
    pat = pattern.replace("\\", "/").strip()
    if pat in ("", "*"):
        return True
    if "/" not in pat:
        return fnmatch.fnmatch(filename, pat)

    # 兼容 '**/*.py' 匹配根目录 'foo.py' 以及 'a/b/foo.py'
    candidates = [pat]
    while pat.startswith("**/"):
        pat = pat[3:]
        candidates.append(pat)
    rel_obj = PurePosixPath(rel_posix)
    for cand in candidates:
        if "/" not in cand and fnmatch.fnmatch(filename, cand):
            return True
        if fnmatch.fnmatch(rel_posix, cand):
            return True
        try:
            if rel_obj.match(cand):
                return True
        except ValueError:
            continue
    return False


def _diff_preview_reason(
    path: str,
    new_content: str,
    old_text: Optional[str] = None,
    new_text: Optional[str] = None,
    replace_all: bool = False,
) -> str:
    """P4-3：为路径确认生成 unified diff 变更预览（附加到 reason）。

    - write/force_write：现有内容 vs 新内容
    - edit：old_text 替换后的全文 vs 原全文
    - 新文件标注"新建文件"；diff 超长截断，确认消息不能被撑爆
    """
    import difflib
    import itertools

    old_content = ""
    exists = os.path.exists(path)
    if exists:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                old_content = f.read()
        except OSError:
            old_content = ""

    if old_text is not None:
        count = -1 if replace_all else 1
        applied = old_content.replace(old_text, new_text or "", count)
        old_side, new_side = old_content, applied
    else:
        old_side, new_side = old_content, new_content

    old_lines = old_side.splitlines(keepends=True)
    new_lines = new_side.splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile="旧内容",
        tofile="新内容",
        lineterm="",
    )
    lines = list(itertools.islice(diff, 61))
    text = "\n".join(lines)
    if len(lines) >= 61:
        text += "\n…（diff 已截断）"

    header = "变更预览（unified diff）：" if exists else "变更预览（新建文件）："
    return f"{header}\n```diff\n{text}\n```"


def _emit_file_diff(path: str, old_content: Optional[str], new_content: str) -> None:
    """写/改文件后在主终端展示紧凑彩色 Diff（旁路渲染，子代理静默，失败不阻断写入）。"""
    if is_subagent_mode():
        return
    try:
        from ..cli.display import display

        show_diff = getattr(display, "show_diff", None)
        if callable(show_diff):
            show_diff(path, old_content, new_content)
    except Exception:
        pass


def _atomic_write(path: str, content: str, newline: Optional[str] = None) -> None:
    """Write file atomically using temp+rename pattern.

    This prevents file corruption if the process crashes mid-write.
    """
    # 收敛批次③：写前记录原始状态（/rewind 代码回退的数据底座）。
    # 同路径只记最早一次；日志是旁路设施，失败不弄断写入。
    from ..utils.file_history import record_before_write

    record_before_write(path)

    dir_name = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as f:
            f.write(content)
        os.replace(tmp_path, path)  # 原子操作
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# Current agent ID (set by agent context) - uses contextvars for asyncio-safe isolation
_current_agent_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "current_agent_id", default="main"
)

# Sub-agent mode flag (set when spawning sub-agents) - uses contextvars for asyncio-safe isolation
_is_subagent_mode: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "is_subagent_mode", default=False
)


def set_current_agent(agent_id: str) -> None:
    """Set the current agent ID for lock ownership."""
    _current_agent_id.set(agent_id)


def get_current_agent() -> str:
    """Get the current agent ID."""
    return _current_agent_id.get()


def set_subagent_mode(is_subagent: bool) -> None:
    """Set whether the current agent is a sub-agent.

    Sub-agents cannot request user confirmation for path access.
    Paths outside workspace will be directly rejected instead of
    waiting for confirmation.
    """
    _is_subagent_mode.set(is_subagent)


def is_subagent_mode() -> bool:
    """Check if current agent is a sub-agent."""
    return _is_subagent_mode.get()


class ReadFileTool(BaseTool):
    """Read file contents."""

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return "[PREFERRED] Read the contents of a file. Use this tool instead of shell commands like 'cat'. Supports optional line range."

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file to read",
                },
                "start_line": {
                    "type": "integer",
                    "description": "Starting line number (optional)",
                },
                "end_line": {
                    "type": "integer",
                    "description": "Ending line number (optional)",
                },
            },
            "required": ["path"],
        }

    @property
    def examples(self) -> list:
        return [
            {
                "description": "Read entire file content",
                "input": {"path": "src/main.py"},
                "expected_output": "def main():\n    print('Hello')\n...",
            },
            {
                "description": "Read specific line range (lines 10-20)",
                "input": {"path": "README.md", "start_line": 10, "end_line": 20},
                "expected_output": "## Installation\n\npip install package\n...",
            },
            {
                "description": "Read configuration file",
                "input": {"path": "config/settings.json"},
                "expected_output": '{"database": "localhost", "port": 5432}',
            },
        ]

    async def execute(self, path: str, start_line: int = None, end_line: int = None) -> str:
        from mini_claude.config.settings import settings

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        # Sub-agents cannot request path confirmation - directly reject if outside workspace
        is_valid, reason = checker.check_file_read(
            path, require_confirmation=not is_subagent_mode()
        )
        if not is_valid:
            return f"Error: {reason}"

        # Acquire read lock
        agent_id = get_current_agent()
        success, lock_msg = await file_lock_manager.acquire_lock(path, agent_id, "read")
        if not success:
            return f"Error: {lock_msg}"

        try:
            with open(path, "r", encoding="utf-8") as f:
                lines = f.readlines()

            if start_line is not None:
                lines = lines[start_line - 1 :]
            if end_line is not None:
                lines = lines[: end_line - (start_line or 1) + 1]

            content = "".join(lines)
            from ..utils.file_tracker import record_file_snapshot
            from ..utils.result_clip import clip_tool_result

            record_file_snapshot(path)
            return clip_tool_result(content, spill_to_file=True, tool_name=self.name)

        except Exception as e:
            return f"Error reading file: {e}"
        finally:
            await file_lock_manager.release_lock(path, agent_id)


class WriteFileTool(BaseTool):
    """Write content to a file."""

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return "[PREFERRED] Create or overwrite a file with content. Use this tool instead of shell commands like 'echo > file' or 'cat > file'. Automatically creates parent directories."

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file to write",
                },
                "content": {
                    "type": "string",
                    "description": "Content to write to the file",
                },
            },
            "required": ["path", "content"],
        }

    @property
    def examples(self) -> list:
        return [
            {
                "description": "Create a new Python file",
                "input": {
                    "path": "src/utils.py",
                    "content": "def helper():\n    return 'Hello'",
                },
                "expected_output": "Successfully wrote 32 characters to src/utils.py",
            },
            {
                "description": "Write JSON configuration",
                "input": {
                    "path": "config.json",
                    "content": '{"debug": true, "port": 8080}',
                },
                "expected_output": "Successfully wrote 28 characters to config.json",
            },
            {
                "description": "Create file in nested directory (auto-creates dirs)",
                "input": {
                    "path": "src/api/routes.py",
                    "content": "# API routes\nfrom flask import Blueprint",
                },
                "expected_output": "Successfully wrote 38 characters to src/api/routes.py",
            },
        ]

    async def execute(self, path: str, content: str) -> str:
        from mini_claude.config.settings import settings

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        # Sub-agents cannot request path confirmation - directly reject if outside workspace
        try:
            is_valid, reason = checker.check_file_write(
                path, require_confirmation=not is_subagent_mode()
            )
        except PathConfirmationRequired as e:
            # P4-3：确认请求附带 unified diff 变更预览
            raise PathConfirmationRequired(
                e.path, e.reason + "\n\n" + _diff_preview_reason(path, content)
            )
        if not is_valid:
            return f"Error: {reason}"

        # Acquire write lock
        agent_id = get_current_agent()
        success, lock_msg = await file_lock_manager.acquire_lock(path, agent_id, "write")
        if not success:
            return f"Error: {lock_msg}"

        # Check for conflicts (file modified since lock acquired)
        has_conflict, conflict_details = await file_lock_manager.check_conflict(path, agent_id)
        if has_conflict:
            await file_lock_manager.release_lock(path, agent_id)
            return f"Error: Conflict detected - {conflict_details}\nUse 'force_write' to overwrite."

        try:
            old_content: Optional[str] = None
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as rf:
                        old_content = rf.read()
                except OSError:
                    old_content = None

            # Create parent directories if needed
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)

            _atomic_write(path, content)

            # Update version tracking & session file snapshot
            await file_lock_manager.update_version(path, agent_id)
            from ..utils.diagnostics import check_file_diagnostics
            from ..utils.file_tracker import record_file_snapshot

            record_file_snapshot(path)
            _emit_file_diff(path, old_content, content)
            diag = check_file_diagnostics(path, content)

            return f"Successfully wrote {len(content)} characters to {path}{diag}"

        except Exception as e:
            return f"Error writing file: {e}"
        finally:
            await file_lock_manager.release_lock(path, agent_id)


class EditFileTool(BaseTool):
    """Edit a file by replacing text."""

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "[PREFERRED] Edit a file by exact text replacement. By default old_text must match "
            "uniquely in the file to prevent accidental edits at the wrong location; include "
            "enough surrounding lines to disambiguate, or set replace_all=true to replace all occurrences."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file to edit",
                },
                "old_text": {
                    "type": "string",
                    "description": "Exact text to find (must be unique unless replace_all is true)",
                },
                "new_text": {
                    "type": "string",
                    "description": "Replacement text",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace every occurrence of old_text in the file (default: false)",
                    "default": False,
                },
            },
            "required": ["path", "old_text", "new_text"],
        }

    async def execute(
        self, path: str, old_text: str, new_text: str, replace_all: bool = False
    ) -> str:
        from mini_claude.config.settings import settings

        if not old_text:
            return "Error: 'old_text' cannot be empty. Use write_file to create or overwrite files."

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        # Sub-agents cannot request path confirmation - directly reject if outside workspace
        try:
            is_valid, reason = checker.check_file_write(
                path, require_confirmation=not is_subagent_mode()
            )
        except PathConfirmationRequired as e:
            # P4-3：edit 确认附带替换后的 unified diff
            old_content = ""
            if os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        old_content = f.read()
                except OSError:
                    old_content = ""
            raise PathConfirmationRequired(
                e.path,
                e.reason
                + "\n\n"
                + _diff_preview_reason(
                    path,
                    old_content,
                    old_text=old_text,
                    new_text=new_text,
                    replace_all=replace_all,
                ),
            )
        if not is_valid:
            return f"Error: {reason}"

        # Acquire write lock
        agent_id = get_current_agent()
        success, lock_msg = await file_lock_manager.acquire_lock(path, agent_id, "write")
        if not success:
            return f"Error: {lock_msg}"

        # Check for conflicts
        has_conflict, conflict_details = await file_lock_manager.check_conflict(path, agent_id)
        if has_conflict:
            await file_lock_manager.release_lock(path, agent_id)
            return (
                f"Error: Conflict detected - {conflict_details}\n"
                "Use 'force_write' to overwrite if intentional."
            )

        # Stale File Guard：若本会话之前读过此文件、但期间被外部/用户改写，拒绝盲盖并提示重读
        from ..utils.file_tracker import check_external_modification, record_file_snapshot

        stale_err = check_external_modification(path)
        if stale_err:
            await file_lock_manager.release_lock(path, agent_id)
            return f"Error: {stale_err}"

        try:
            # newline="" 保留原文件真实行尾（CRLF vs LF），避免编辑后破坏行尾一致性
            with open(path, "r", encoding="utf-8", newline="") as f:
                content = f.read()

            uses_crlf = "\r\n" in content
            exact_count = content.count(old_text)

            if exact_count > 0:
                if exact_count > 1 and not replace_all:
                    return (
                        f"Error: Found {exact_count} occurrences of old_text in "
                        f"'{os.path.basename(path)}'. Include more surrounding context in "
                        "old_text to make it unique, or set replace_all=True to replace all."
                    )
                adj_new = new_text
                if uses_crlf and "\r\n" not in new_text and "\n" in new_text:
                    adj_new = new_text.replace("\n", "\r\n")
                new_content = (
                    content.replace(old_text, adj_new)
                    if replace_all
                    else content.replace(old_text, adj_new, 1)
                )
            else:
                # CRLF / LF 归一化回退匹配（解决 Windows 文件 CRLF 与模型输出 LF 不一致）
                norm_content = content.replace("\r\n", "\n")
                norm_old = old_text.replace("\r\n", "\n")
                norm_count = norm_content.count(norm_old)
                if norm_count == 0:
                    return (
                        f"Error: Text not found in file '{os.path.basename(path)}'. "
                        "Text may have changed since last read. "
                        "Use read_file to get the latest content before editing."
                    )
                if norm_count > 1 and not replace_all:
                    return (
                        f"Error: Found {norm_count} occurrences of old_text in "
                        f"'{os.path.basename(path)}'. Include more surrounding context in "
                        "old_text to make it unique, or set replace_all=True to replace all."
                    )
                norm_new = new_text.replace("\r\n", "\n")
                replaced_norm = (
                    norm_content.replace(norm_old, norm_new)
                    if replace_all
                    else norm_content.replace(norm_old, norm_new, 1)
                )
                new_content = replaced_norm.replace("\n", "\r\n") if uses_crlf else replaced_norm

            _atomic_write(path, new_content, newline="")

            # Update version tracking & session file snapshot
            await file_lock_manager.update_version(path, agent_id)
            record_file_snapshot(path)
            _emit_file_diff(path, content, new_content)

            from ..utils.diagnostics import check_file_diagnostics

            diag = check_file_diagnostics(path, new_content)
            return f"Successfully edited {path}{diag}"

        except Exception as e:
            return f"Error editing file: {e}"
        finally:
            await file_lock_manager.release_lock(path, agent_id)


class ListDirTool(BaseTool):
    """List directory contents."""

    @property
    def name(self) -> str:
        return "list_dir"

    @property
    def description(self) -> str:
        return "[PREFERRED] List contents of a directory. Use this tool instead of shell commands like 'ls' or 'dir'."

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the directory (default: current directory)",
                },
            },
            "required": [],
        }

    async def execute(self, path: str = ".") -> str:
        from mini_claude.config.settings import settings

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        is_valid, reason = checker.check_path(path)
        if not is_valid:
            return f"Error: {reason}"

        try:
            entries = []
            for entry in sorted(os.listdir(path)):
                full_path = os.path.join(path, entry)
                if os.path.isdir(full_path):
                    entries.append(f"[DIR] {entry}/")
                else:
                    size = os.path.getsize(full_path)
                    entries.append(f"[FILE] {entry} ({size} bytes)")

            return "\n".join(entries) or "Empty directory"

        except Exception as e:
            return f"Error listing directory: {e}"


class SearchFilesTool(BaseTool):
    """Search for files by pattern (recursive by default, skipping ignored dirs)."""

    @property
    def name(self) -> str:
        return "search_files"

    @property
    def description(self) -> str:
        return (
            "[PREFERRED] Recursively search for files matching a glob pattern (e.g. '*.py', "
            "'src/**/*.ts'). Automatically skips .git, node_modules, .venv, __pycache__, dist, build."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "Glob pattern to search for (e.g. '*.py' or 'src/**/*.py')",
                },
                "path": {
                    "type": "string",
                    "description": "Base directory to search from (default: workspace root)",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of matching paths to return (default: 200)",
                    "default": 200,
                },
            },
            "required": ["pattern"],
        }

    async def execute(self, pattern: str, path: str = ".", max_results: int = 200) -> str:
        from mini_claude.config.settings import settings

        if not pattern or not pattern.strip():
            return "Error: 'pattern' cannot be empty"

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        is_valid, reason = checker.check_path(path)
        if not is_valid:
            return f"Error: {reason}"
        if not os.path.isdir(path):
            return f"Error: Directory not found: {path}"

        def _walk_files() -> List[str]:
            matched: List[str] = []
            pat_parts = set(pattern.replace("\\", "/").split("/"))
            for root, dirs, files in os.walk(path):
                # 原地剪枝噪音目录（若 pattern 显式点名某目录则放行该目录）
                dirs[:] = [
                    d for d in sorted(dirs) if d not in DEFAULT_IGNORED_DIRS or d in pat_parts
                ]
                for fname in sorted(files):
                    full = os.path.join(root, fname)
                    rel = os.path.relpath(full, path)
                    rel_posix = rel.replace("\\", "/")
                    if _matches_glob(rel_posix, fname, pattern):
                        matched.append(rel)
            return matched

        try:
            matches = await asyncio.to_thread(_walk_files)
            if not matches:
                return f"No files found matching: {pattern}"
            limit = max(1, int(max_results))
            if len(matches) > limit:
                shown = "\n".join(matches[:limit])
                return f"{shown}\n... [{len(matches) - limit} more files omitted]"
            return "\n".join(matches)
        except Exception as e:
            return f"Error searching files: {e}"


class SearchContentTool(BaseTool):
    """Search for text or regex in files recursively, skipping ignored/binary files."""

    @property
    def name(self) -> str:
        return "search_content"

    @property
    def description(self) -> str:
        return (
            "[PREFERRED] Recursively search file contents by literal text or regex across a "
            "directory or a single file path. Automatically skips .git, node_modules, .venv, "
            "__pycache__, and binary files."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Text or regular expression to search for",
                },
                "pattern": {
                    "type": "string",
                    "description": "Optional file glob filter when path is a directory (e.g. '*.py', 'src/**/*.ts'; default: '*')",
                },
                "path": {
                    "type": "string",
                    "description": "Directory or single file path to search (default: workspace root)",
                },
                "regex": {
                    "type": "boolean",
                    "description": "Treat query as a regular expression (default: false)",
                    "default": False,
                },
                "case_sensitive": {
                    "type": "boolean",
                    "description": "Match case-sensitively (default: false)",
                    "default": False,
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum matching lines to return (default: 50)",
                    "default": 50,
                },
            },
            "required": ["query"],
        }

    async def execute(
        self,
        query: str,
        pattern: str = "*",
        path: str = ".",
        regex: bool = False,
        case_sensitive: bool = False,
        max_results: int = 50,
    ) -> str:
        from mini_claude.config.settings import settings

        if not query:
            return "Error: 'query' cannot be empty"

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        is_valid, reason = checker.check_path(path)
        if not is_valid:
            return f"Error: {reason}"
        is_single_file = os.path.isfile(path)
        if not is_single_file and not os.path.isdir(path):
            return f"Error: Path not found: {path}"
        if is_single_file:
            ok_read, read_reason = checker.check_file_read(path, require_confirmation=False)
            if not ok_read:
                return f"Error: {read_reason}"

        flags = 0 if case_sensitive else re.IGNORECASE
        compiled_re: Optional[re.Pattern] = None
        if regex:
            try:
                compiled_re = re.compile(query, flags)
            except re.error as err:
                return f"Error: Invalid regex pattern: {err}"

        needle = query if case_sensitive else query.lower()
        limit = max(1, int(max_results))

        def _scan_one_file(full_path: str, display_path: str, results: List[str]) -> bool:
            try:
                size = os.path.getsize(full_path)
            except OSError:
                return False
            if size == 0 or size > 1_000_000:
                return False

            # 快速二进制嗅探：前 2KB 含空字节则跳过
            try:
                with open(full_path, "rb") as bf:
                    sample = bf.read(2048)
                if b"\x00" in sample:
                    return False
                with open(full_path, "r", encoding="utf-8", errors="replace") as tf:
                    for line_no, line in enumerate(tf, 1):
                        match_pos = -1
                        if compiled_re is not None:
                            m = compiled_re.search(line)
                            if m:
                                match_pos = m.start()
                        else:
                            hay = line if case_sensitive else line.lower()
                            match_pos = hay.find(needle)
                        if match_pos >= 0:
                            clean = line.rstrip("\r\n")
                            if len(clean) > 300:
                                start = max(0, match_pos - 120)
                                end = min(len(clean), match_pos + 180)
                                prefix = "..." if start > 0 else ""
                                suffix = "..." if end < len(clean) else ""
                                snippet = f"{prefix}{clean[start:end].strip()}{suffix}"
                            else:
                                snippet = clean.strip()
                            results.append(f"{display_path}:{line_no}: {snippet}")
                            if len(results) >= limit:
                                return True
            except OSError:
                return False
            return False

        def _search_sync() -> Tuple[List[str], bool]:
            results: List[str] = []
            if is_single_file:
                try:
                    disp = os.path.relpath(path, settings.workspace_root)
                except ValueError:
                    disp = os.path.basename(path)
                truncated = _scan_one_file(path, disp, results)
                return results, truncated

            pat_parts = set((pattern or "*").replace("\\", "/").split("/"))

            for root, dirs, files in os.walk(path):
                dirs[:] = [
                    d for d in sorted(dirs) if d not in DEFAULT_IGNORED_DIRS or d in pat_parts
                ]
                for fname in sorted(files):
                    full_path = os.path.join(root, fname)
                    rel_path = os.path.relpath(full_path, path)
                    rel_posix = rel_path.replace("\\", "/")

                    if not _matches_glob(rel_posix, fname, pattern or "*"):
                        continue

                    ok_read, _ = checker.check_file_read(full_path, require_confirmation=False)
                    if not ok_read:
                        continue

                    if _scan_one_file(full_path, rel_path, results):
                        return results, True

            return results, False

        try:
            results, truncated = await asyncio.to_thread(_search_sync)
            if not results:
                return f"No matches found for: {query}"
            out = "\n".join(results)
            if truncated:
                out += f"\n... [truncated at {limit} matches]"
            return out
        except Exception as e:
            return f"Error searching content: {e}"


# Register all file tools
register_tool(ReadFileTool())
register_tool(WriteFileTool())
register_tool(EditFileTool())
register_tool(ListDirTool())
register_tool(SearchFilesTool())
register_tool(SearchContentTool())


class ListLocksTool(BaseTool):
    """List all active file locks."""

    @property
    def name(self) -> str:
        return "list_locks"

    @property
    def description(self) -> str:
        return "List all active file locks in the workspace"

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {},
            "required": [],
        }

    async def execute(self) -> str:
        locks = file_lock_manager.get_all_locks()

        if not locks:
            return "No active file locks"

        lines = ["Active file locks:"]
        for path, info in locks.items():
            lines.append(f"  {path}")
            lines.append(f"    Agent: {info['agent_id']}")
            lines.append(f"    Type: {info['lock_type']}")
            lines.append(f"    Since: {info['locked_at']}")

        return "\n".join(lines)


class ForceWriteTool(BaseTool):
    """Force write to a file, ignoring conflicts."""

    @property
    def name(self) -> str:
        return "force_write"

    @property
    def description(self) -> str:
        return "Force write to a file, overwriting any changes (use with caution)"

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to the file to write",
                },
                "content": {
                    "type": "string",
                    "description": "Content to write to the file",
                },
            },
            "required": ["path", "content"],
        }

    async def execute(self, path: str, content: str) -> str:
        from mini_claude.config.settings import settings

        # Resolve relative path to workspace
        if not os.path.isabs(path):
            path = os.path.join(settings.workspace_root, path)

        checker = SafetyChecker()
        try:
            is_valid, reason = checker.check_file_write(path)
        except PathConfirmationRequired as e:
            raise PathConfirmationRequired(
                e.path, e.reason + "\n\n" + _diff_preview_reason(path, content)
            )
        if not is_valid:
            return f"Error: {reason}"

        agent_id = get_current_agent()

        # Force release any existing lock (regardless of owner)
        if file_lock_manager.get_lock_info(path):
            await file_lock_manager.force_release(path)

        # Acquire fresh lock
        success, lock_msg = await file_lock_manager.acquire_lock(path, agent_id, "write")
        if not success:
            return f"Error: Could not acquire lock: {lock_msg}"

        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)

            _atomic_write(path, content)

            await file_lock_manager.update_version(path, agent_id)
            from ..utils.file_tracker import record_file_snapshot

            record_file_snapshot(path)

            return f"Force wrote {len(content)} characters to {path}"

        except Exception as e:
            return f"Error force writing file: {e}"
        finally:
            await file_lock_manager.release_lock(path, agent_id)


# Register lock management tools
register_tool(ListLocksTool())
register_tool(ForceWriteTool())


# Import for type checking
