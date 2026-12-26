"""Repo Map 工具：快速列出目录或文件的代码符号大纲（类/函数/接口及行号）。"""

import asyncio
import os
from typing import Any, Dict

from .base import BaseTool, register_tool
from ..utils.repo_context import build_repo_map
from ..utils.safety import validate_path


class RepoMapTool(BaseTool):
    """生成代码库或指定子目录的符号地图，辅助快速定位定义与架构。"""

    @property
    def name(self) -> str:
        return "repo_map"

    @property
    def description(self) -> str:
        return (
            "[PREFERRED] Generate a compact symbol outline (classes, functions, methods, "
            "interfaces with line numbers) for the workspace or a subdirectory/file. "
            "Use this to understand codebase architecture quickly before reading individual files."
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Directory or file path to map (default: workspace root)",
                },
                "max_files": {
                    "type": "integer",
                    "description": "Maximum number of source files to include (default: 60)",
                    "default": 60,
                },
            },
            "required": [],
        }

    async def execute(self, path: str = ".", max_files: int = 60) -> str:
        from mini_claude.config.settings import settings
        from .file_ops import is_subagent_mode

        target = path or "."
        if not os.path.isabs(target):
            target = os.path.join(settings.workspace_root, target)

        is_valid, reason = validate_path(target, require_confirmation=not is_subagent_mode())
        if not is_valid:
            return f"Error: {reason}"

        clamped_files = max(1, min(int(max_files or 60), 200))
        return await asyncio.to_thread(build_repo_map, target, clamped_files, 6000)


register_tool(RepoMapTool())
