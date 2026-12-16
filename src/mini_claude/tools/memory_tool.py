"""memory_save tool - model-invocable persistent Markdown memory.

对齐 Claude Code Auto-Memory 思路：模型在用户明确要求"记住..."或确认了可复用的
项目专属约定/踩坑教训时，主动将单条记忆写入 CLAUDE.local.md / CLAUDE.md /
~/.mini-claude/CLAUDE.md；写入前拦截敏感密钥并自动幂等去重，下一轮调用起经
build_system_messages() 自动永久生效。
"""

from typing import Any, Dict

from .base import BaseTool, register_tool
from ..utils.claudemd import save_memory_entry
from ..utils.safety import check_sensitive_input


class MemorySaveTool(BaseTool):
    """Persist a reusable project convention, pitfall, or user preference across sessions."""

    @property
    def name(self) -> str:
        return "memory_save"

    @property
    def description(self) -> str:
        return (
            "Save a concise, reusable memory entry across sessions (written to CLAUDE.md files "
            "and automatically loaded in every future turn). Use when the user asks you to "
            "remember a rule/preference, corrects a recurring habit, or when you confirm a "
            "non-obvious project convention/pitfall. Scopes: 'local' (default, workspace "
            "CLAUDE.local.md), 'project' (shared workspace CLAUDE.md), 'user' (global "
            "~/.mini-claude/CLAUDE.md). Never store secrets or API keys."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "Single concise, actionable memory statement to persist",
                },
                "scope": {
                    "type": "string",
                    "enum": ["local", "project", "user"],
                    "description": (
                        "Where to store: 'local' (workspace CLAUDE.local.md, default), "
                        "'project' (shared workspace CLAUDE.md), or 'user' (global ~/.mini-claude/CLAUDE.md)"
                    ),
                    "default": "local",
                },
            },
            "required": ["content"],
        }

    async def execute(self, content: str, scope: str = "local") -> str:
        if not content or not content.strip():
            return "Error: 'content' cannot be empty"

        sensitive = check_sensitive_input(content)
        if sensitive.get("detected") and sensitive.get("severity") in ("high", "medium"):
            cats = ", ".join(sensitive.get("patterns", []))
            return f"Error: 拒绝写入记忆——检测到疑似敏感凭据（{cats}），禁止将密钥存入 CLAUDE.md。"

        try:
            path, added = save_memory_entry(content, scope=scope)
        except ValueError as e:
            return f"Error: {e}"
        except OSError as e:
            return f"Error: 写入记忆文件失败: {e}"

        if not added:
            return f"Memory already exists in {path} (skipped duplicate)."
        return f"Memory saved ({scope}) to {path}: {content.strip()}"


register_tool(MemorySaveTool())
