"""REPL 交互增强：斜杠命令与 @文件 模糊补全、@文件/@图片 展开、!shell 终端直通。"""

import asyncio
import os
from pathlib import Path
import re
import time
from typing import Dict, List, Tuple

from prompt_toolkit.completion import Completer, Completion

from ..llm.provider import IMAGE_EXTENSIONS
from ..tools.file_ops import DEFAULT_IGNORED_DIRS

_FILE_MENTION_RE = re.compile(r"(?<![\w@])@([^\s@,;:'\"()\[\]{}]+)")

_COMMAND_HINTS: Dict[str, str] = {
    "/help": "显示所有命令帮助",
    "/exit": "退出 REPL",
    "/clear": "清屏",
    "/model": "查看或热切换模型",
    "/think": "查看或切换思考深度（off / low / high / auto）",
    "/diff": "查看工作区或本会话代码变更 Diff",
    "/undo": "撤销最近一次文件编辑（/undo all 撤销全部）",
    "/init": "扫描项目结构生成 CLAUDE.md",
    "/cost": "查看 Token 用量、缓存命中率与费用估算",
    "/map": "生成代码库符号大纲地图",
    "/compact": "压缩会话历史释放上下文",
    "/rewind": "回退对话或代码到历史回合",
    "/permissions": "查看或切换权限模式（Shift+Tab 循环）",
    "/memory": "管理项目/本地/用户持久记忆",
    "/profile": "查看或配置用户偏好画像",
    "/save": "保存当前会话存档",
    "/load": "加载历史会话存档",
    "/resume": "断点恢复历史会话",
    "/reset": "清空当前对话并开启新线程",
    "/skills": "列出可用 Skills",
    "/skill": "激活指定 Skill",
    "/mcp": "管理 MCP 服务器与工具",
    "/hooks": "查看已配置 Hooks",
    "/add-dir": "追加额外工作目录",
    "/status": "查看会话状态",
    "/tokens": "查看 Token 预算占用",
}


class MiniClaudeCompleter(Completer):
    """支持 `/` 斜杠命令、Skills/MCP prompt 以及 `@path` 模糊路径补全。"""

    def __init__(self, max_files: int = 1500, cache_ttl: float = 5.0) -> None:
        self._max_files = max_files
        self._cache_ttl = cache_ttl
        self._cached_root = ""
        self._cached_ts = 0.0
        self._cached_files: List[str] = []

    def _list_workspace_files(self, workspace_root: str) -> List[str]:
        now = time.monotonic()
        if (
            workspace_root == self._cached_root
            and (now - self._cached_ts) < self._cache_ttl
            and self._cached_files
        ):
            return self._cached_files

        files_out: List[str] = []
        base = Path(workspace_root)
        if base.is_dir():
            for cur_root, dirs, files in os.walk(str(base)):
                dirs[:] = sorted(
                    d for d in dirs if d not in DEFAULT_IGNORED_DIRS and not d.startswith(".")
                )
                for fname in sorted(files):
                    rel = Path(cur_root, fname).relative_to(base).as_posix()
                    files_out.append(rel)
                    if len(files_out) >= self._max_files:
                        break
                if len(files_out) >= self._max_files:
                    break

        self._cached_root = workspace_root
        self._cached_ts = now
        self._cached_files = files_out
        return files_out

    def get_completions(self, document, complete_event):
        text_before = document.text_before_cursor

        # 1. 行首斜杠命令补全
        stripped = text_before.lstrip()
        if stripped.startswith("/") and " " not in stripped:
            prefix = stripped.lower()
            candidates: Dict[str, str] = {}
            try:
                from .commands.base import get_command_registry

                for cmd in get_command_registry().get_all_commands():
                    candidates[cmd] = _COMMAND_HINTS.get(cmd, "")
            except Exception:
                candidates.update(_COMMAND_HINTS)

            for cmd in sorted(candidates):
                if cmd.startswith(prefix):
                    yield Completion(
                        cmd,
                        start_position=-len(stripped),
                        display_meta=candidates[cmd],
                    )
            return

        # 2. `@path` 模糊文件补全
        m = re.search(r"(?:^|\s)@([^\s@]*)$", text_before)
        if m:
            query = m.group(1).lower()
            from ..config.settings import settings

            ws = getattr(settings, "workspace_root", "") or os.getcwd()
            all_files = self._list_workspace_files(ws)
            matched = []
            for rel in all_files:
                low = rel.lower()
                if not query or query in low:
                    score = (
                        0
                        if low.startswith(query)
                        else (1 if os.path.basename(low).startswith(query) else 2)
                    )
                    matched.append((score, len(rel), rel))
            matched.sort()
            for _, _, rel in matched[:25]:
                yield Completion(
                    f"@{rel}",
                    start_position=-(len(m.group(1)) + 1),
                    display_meta="image"
                    if Path(rel).suffix.lower() in IMAGE_EXTENSIONS
                    else "file",
                )


def _is_sensitive_mention_path(path_str: str) -> bool:
    """拦截 .env / 私钥 / 凭据类敏感文件，防止 @mention 意外把密钥塞进提示词。"""
    from ..utils.safety import SENSITIVE_PATH_PATTERNS

    norm = path_str.replace("\\", "/")
    name = os.path.basename(norm).lower()
    if name == ".env" or (
        name.startswith(".env.")
        and not any(s in name for s in ("example", "sample", "template", "dist"))
    ):
        return True
    for pat in SENSITIVE_PATH_PATTERNS:
        if re.search(pat, norm, re.IGNORECASE):
            return True
    return False


def expand_file_mentions(
    text: str,
    workspace_root: str,
    max_files: int = 5,
    max_file_chars: int = 12000,
    max_total_chars: int = 36000,
) -> Tuple[str, List[str], List[str]]:
    """展开用户输入中的 `@path` 引用为受安全边界保护的附带文件块或图片路径列表。

    - 仅附带通过 `SafetyChecker.check_file_read(require_confirmation=False)` 且不命中敏感凭据
      守卫的工作区内文件，杜绝 `.env` / `.ssh` / 私钥 / 沙箱外文件被静默附带；
    - 图片文件（.png/.jpg/.webp/.gif）走多模态图片通道返回在 `attached_images`；
    - 不存在的 `@token`（如普通 `@someone` 或装饰器 `@pytest`）原文保留，零打扰。

    Returns:
        (expanded_text, attached_text_rels, attached_image_abs_paths)
    """
    from ..utils.safety import SafetyChecker

    if "@" not in (text or ""):
        return text, [], []

    checker = SafetyChecker()
    ws_path = Path(workspace_root or os.getcwd())
    seen = set()
    attached_text: List[str] = []
    attached_images: List[str] = []
    blocks: List[str] = []
    used_chars = 0

    for m in _FILE_MENTION_RE.finditer(text):
        spec = m.group(1).strip()
        if not spec or spec in seen:
            continue
        candidate = Path(spec) if os.path.isabs(spec) else (ws_path / spec)
        if not candidate.is_file():
            continue
        abs_str = str(candidate.resolve())
        if _is_sensitive_mention_path(abs_str) or _is_sensitive_mention_path(spec):
            continue
        ok, _ = checker.check_file_read(abs_str, require_confirmation=False)
        if not ok:
            continue
        seen.add(spec)

        if candidate.suffix.lower() in IMAGE_EXTENSIONS:
            attached_images.append(abs_str)
            continue

        if len(attached_text) >= max_files or used_chars >= max_total_chars:
            continue

        try:
            content = candidate.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue

        budget = min(max_file_chars, max_total_chars - used_chars)
        if len(content) > budget:
            content = content[:budget] + f"\n[...已截断，原始 {len(content)} 字符]"
        used_chars += len(content)
        try:
            rel_label = candidate.resolve().relative_to(ws_path.resolve()).as_posix()
        except ValueError:
            rel_label = spec
        attached_text.append(rel_label)
        blocks.append(f'<attached_file path="{rel_label}">\n{content}\n</attached_file>')

    if not blocks:
        return text, [], attached_images

    expanded = text + "\n\n" + "\n\n".join(blocks)
    return expanded, attached_text, attached_images


async def run_shell_passthrough(command: str, timeout: int = 60) -> Tuple[int, str]:
    """执行 REPL 里的 `!command` 用户直通 Shell 命令（共享会话 cwd 与 env，不经 LLM）。"""
    from ..tools.bash import (
        _cd_prefix,
        _extract_cwd,
        _parse_env_assignments,
        _read_cwd_and_rc_files,
        _resolve_initial_cwd,
        _session_env,
        _wrap_cwd_capture,
        decode_subprocess_output,
        set_session_cwd,
    )

    cmd = (command or "").strip()
    if not cmd:
        return 0, ""

    _session_env.update(_parse_env_assignments(cmd))
    initial_cwd = _resolve_initial_cwd()
    wrapped = _cd_prefix() + cmd
    wrapped, capture_base = _wrap_cwd_capture(wrapped)

    process = await asyncio.create_subprocess_shell(
        wrapped,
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
        return 124, f"Command timed out after {timeout}s"

    parts: List[str] = []
    if stdout:
        parts.append(decode_subprocess_output(stdout).rstrip("\r\n"))
    if stderr:
        parts.append(decode_subprocess_output(stderr).rstrip("\r\n"))
    output = "\n".join(p for p in parts if p)
    exit_code = int(process.returncode or 0)

    if os.name == "nt":
        new_cwd, captured_rc = _read_cwd_and_rc_files(capture_base)
        if new_cwd:
            set_session_cwd(new_cwd)
        if captured_rc is not None:
            exit_code = captured_rc
    else:
        stripped = _extract_cwd(output)
        if stripped is not None:
            output = stripped

    return exit_code, output
