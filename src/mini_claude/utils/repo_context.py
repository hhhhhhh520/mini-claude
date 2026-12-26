"""Git 轻量环境快照 + 零依赖多语言代码符号地图（Repo Map）。

1. `get_git_context_block(workspace_root)`：
   在 `<env>` 块附带精简 Git 状态（当前分支、脏文件数及前 6 项、最近 3 条提交标题），
   仅在工作区属于 Git 仓库时生效，带短缓存（TTL=5s）与 0.4s 超时防卡顿。
2. `build_repo_map(root_dir, ...)`：
   用 Python 标准库 `ast`（.py）+ 轻量正则（.ts/.tsx/.js/.jsx/.go/.rs/.java）提取
   类、函数、方法及行号，生成紧凑的代码库结构地图，帮模型跳过盲目 grep 直达目标符号。
"""

import ast
import os
from pathlib import Path
import re
import subprocess
import time
from typing import Dict, List, Optional, Tuple

from ..tools.file_ops import DEFAULT_IGNORED_DIRS

_GIT_CACHE: Dict[str, Tuple[float, str]] = {}
_GIT_CACHE_TTL = 5.0


def _find_git_root(workspace_root: str) -> Optional[Path]:
    try:
        cur = Path(workspace_root).resolve()
    except OSError:
        return None
    for candidate in (cur, *cur.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _run_git(args: List[str], cwd: Path, timeout: float = 0.4) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None


def get_git_context_block(workspace_root: str, use_cache: bool = True) -> str:
    """获取当前工作区的精简 Git 摘要块；非 Git 仓库或失败时返回空串。"""
    if not workspace_root:
        return ""
    now = time.monotonic()
    if use_cache and workspace_root in _GIT_CACHE:
        ts, cached = _GIT_CACHE[workspace_root]
        if now - ts < _GIT_CACHE_TTL:
            return cached

    git_root = _find_git_root(workspace_root)
    if git_root is None:
        _GIT_CACHE[workspace_root] = (now, "")
        return ""

    branch = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], git_root)
    if not branch:
        _GIT_CACHE[workspace_root] = (now, "")
        return ""

    status_raw = _run_git(["status", "--porcelain"], git_root) or ""
    status_lines = [ln for ln in status_raw.splitlines() if ln.strip()]
    log_raw = _run_git(["log", "-n", "3", "--oneline"], git_root) or ""
    log_lines = [ln.strip() for ln in log_raw.splitlines() if ln.strip()]

    lines = ["<git_context>", f"branch: {branch}"]
    if status_lines:
        preview = ", ".join(ln.strip() for ln in status_lines[:6])
        extra = f" (+{len(status_lines) - 6} more)" if len(status_lines) > 6 else ""
        lines.append(f"dirty_files ({len(status_lines)}): {preview}{extra}")
    else:
        lines.append("working_tree: clean")
    if log_lines:
        lines.append("recent_commits:")
        for entry in log_lines:
            lines.append(f"  - {entry[:100]}")
    lines.append("</git_context>")

    block = "\n".join(lines)
    _GIT_CACHE[workspace_root] = (now, block)
    return block


def get_git_branch(workspace_root: str) -> str:
    """轻量读取当前分支名（供 REPL 底部状态栏使用，复用缓存）。"""
    block = get_git_context_block(workspace_root)
    if not block:
        return ""
    for line in block.splitlines():
        if line.startswith("branch: "):
            branch = line[len("branch: ") :].strip()
            dirty = "*" if "dirty_files" in block else ""
            return f"{branch}{dirty}"
    return ""


# ---------- 多语言轻量符号提取 ----------

_REGEX_PATTERNS: Dict[str, List[re.Pattern]] = {
    "js": [
        re.compile(r"^\s*(?:export\s+)?(?:default\s+)?class\s+([A-Za-z_$][\w$]*)"),
        re.compile(
            r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\("
        ),
        re.compile(r"^\s*(?:export\s+)?interface\s+([A-Za-z_$][\w$]*)"),
        re.compile(r"^\s*(?:export\s+)?type\s+([A-Za-z_$][\w$]*)\s*="),
        re.compile(
            r"^\s*(?:export\s+)?const\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"
        ),
    ],
    "go": [
        re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\("),
        re.compile(r"^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b"),
    ],
    "rs": [
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)"),
        re.compile(r"^\s*impl(?:<[^>]*>)?\s+([A-Za-z_][\w:<>]*)"),
    ],
    "java": [
        re.compile(
            r"^\s*(?:public|protected|private)?\s*(?:static\s+)?(?:final\s+|abstract\s+)?(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"
        ),
    ],
}

_EXT_TO_LANG = {
    ".py": "py",
    ".js": "js",
    ".jsx": "js",
    ".ts": "js",
    ".tsx": "js",
    ".mjs": "js",
    ".cjs": "js",
    ".go": "go",
    ".rs": "rs",
    ".java": "java",
}


def _extract_python_symbols(path: Path) -> List[str]:
    try:
        src = path.read_text(encoding="utf-8-sig", errors="replace")
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return []

    symbols: List[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            methods = [
                f"{n.name}()"
                for n in node.body
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (not n.name.startswith("_") or n.name == "__init__")
            ]
            method_hint = (
                f" [{', '.join(methods[:8])}{', ...' if len(methods) > 8 else ''}]"
                if methods
                else ""
            )
            symbols.append(f"L{node.lineno}: class {node.name}{method_hint}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            args = [a.arg for a in node.args.args if a.arg != "self"][:4]
            sig = ", ".join(args) + (", ..." if len(node.args.args) > 4 else "")
            symbols.append(f"L{node.lineno}: {prefix} {node.name}({sig})")
    return symbols


def _extract_regex_symbols(path: Path, lang: str) -> List[str]:
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    patterns = _REGEX_PATTERNS.get(lang, [])
    symbols: List[str] = []
    for idx, line in enumerate(lines, 1):
        for pat in patterns:
            m = pat.match(line)
            if m:
                snippet = line.strip().rstrip("{").strip()[:90]
                symbols.append(f"L{idx}: {snippet}")
                break
    return symbols


def build_repo_map(
    root_dir: str,
    max_files: int = 80,
    max_chars: int = 6000,
) -> str:
    """扫描目录生成紧凑代码符号地图（类/函数/接口及行号）。"""
    base = Path(root_dir)
    if not base.exists():
        return f"Error: Directory not found: {root_dir}"

    code_files: List[Path] = []
    if base.is_file():
        code_files = [base]
        base = base.parent
    else:
        for cur_root, dirs, files in os.walk(str(base)):
            dirs[:] = sorted(
                d for d in dirs if d not in DEFAULT_IGNORED_DIRS and not d.startswith(".")
            )
            for fname in sorted(files):
                ext = Path(fname).suffix.lower()
                if ext in _EXT_TO_LANG:
                    code_files.append(Path(cur_root) / fname)

    if not code_files:
        return f"No supported source files found under {root_dir}"

    sections: List[str] = []
    used_chars = 0
    files_shown = 0
    truncated_files = 0

    for fpath in code_files:
        if files_shown >= max_files:
            truncated_files = len(code_files) - files_shown
            break
        lang = _EXT_TO_LANG.get(fpath.suffix.lower())
        if not lang:
            continue
        syms = (
            _extract_python_symbols(fpath) if lang == "py" else _extract_regex_symbols(fpath, lang)
        )
        if not syms:
            continue
        try:
            rel = fpath.relative_to(base).as_posix()
        except ValueError:
            rel = str(fpath)
        block = f"{rel}\n" + "\n".join(f"  {s}" for s in syms[:30])
        if len(syms) > 30:
            block += f"\n  ... (+{len(syms) - 30} more symbols)"
        if used_chars + len(block) > max_chars and sections:
            truncated_files = len(code_files) - files_shown
            break
        sections.append(block)
        used_chars += len(block) + 2
        files_shown += 1

    if not sections:
        return f"Scanned {len(code_files)} files under {root_dir}, no top-level symbols extracted."

    header = f"Repo Map ({files_shown} files indexed under {base.name or str(base)}):"
    footer = (
        f"\n... ({truncated_files} more source files omitted; pass a narrower path to inspect)"
        if truncated_files > 0
        else ""
    )
    return header + "\n\n" + "\n\n".join(sections) + footer
