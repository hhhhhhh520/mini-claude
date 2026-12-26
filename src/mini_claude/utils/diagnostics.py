"""编辑后即时轻量语法诊断（毫秒级、零外部依赖）。

在 write_file / edit_file 落盘后立刻执行进程内语法检查（Python AST、JSON、TOML），
若引入了语法错误直接附在工具返回文本尾部，让模型在下一轮第一时间自修，
不必浪费一次 run_command 才知道写漏了括号或缩进。
"""

import ast
import json
from pathlib import Path


def check_file_diagnostics(path: str, content: str) -> str:
    """对落盘后的文本内容做快速语法校验；无错误返回空串，有错误返回诊断提示。"""
    if not path or content is None:
        return ""
    suffix = Path(path).suffix.lower()

    if suffix == ".py":
        try:
            ast.parse(content.lstrip("\ufeff"), filename=path)
            return ""
        except SyntaxError as e:
            lineno = e.lineno or "?"
            col = e.offset or "?"
            bad_line = (e.text or "").strip()
            line_hint = f"\n  Offending line: {bad_line}" if bad_line else ""
            return (
                f"\n[Diagnostics] Python {type(e).__name__} in {Path(path).name} "
                f"(line {lineno}, col {col}): {e.msg}{line_hint}"
            )

    if suffix == ".json":
        try:
            json.loads(content.lstrip("\ufeff"))
            return ""
        except json.JSONDecodeError as e:
            return (
                f"\n[Diagnostics] JSONDecodeError in {Path(path).name} "
                f"(line {e.lineno}, col {e.colno}): {e.msg}"
            )

    if suffix == ".toml":
        try:
            import tomllib  # Python 3.11+
        except ImportError:
            return ""
        try:
            tomllib.loads(content.lstrip("\ufeff"))
            return ""
        except Exception as e:
            return f"\n[Diagnostics] TOML parse error in {Path(path).name}: {e}"

    return ""
