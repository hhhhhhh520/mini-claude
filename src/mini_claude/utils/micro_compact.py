"""零成本微压缩（Micro-Compact）：在触发昂贵 LLM 摘要前先折叠早期巨型工具输出。

对齐 Claude Code 的两级上下文卫生策略：
- 保留最近若干条工具输出完整原文（默认 4 条），保证当前正在修的文件和最新报错不失真；
- 将更早之前超过阈值的 ToolMessage 正文折叠为“头两行预览 + 原始字符数提示”，
  保持 assistant.tool_calls 与 role=tool 的 1:1 协议配对完全不变；
- 不修改输入列表或原消息字典（纯函数语义）。
"""

from typing import Any, Dict, List, Tuple

_COMPACT_MARKER = "[已微压缩旧工具输出："


def micro_compact_messages(
    litellm_messages: List[Dict[str, Any]],
    keep_recent_tool_results: int = 4,
    min_chars_to_collapse: int = 1500,
) -> Tuple[List[Dict[str, Any]], int]:
    """折叠早期超长工具结果，返回 (新消息列表, 节省字符数)。"""
    if not litellm_messages:
        return list(litellm_messages), 0

    tool_indices = [i for i, m in enumerate(litellm_messages) if m.get("role") == "tool"]
    if len(tool_indices) <= keep_recent_tool_results:
        return list(litellm_messages), 0

    collapsible = set(tool_indices[:-keep_recent_tool_results])
    result: List[Dict[str, Any]] = []
    saved_chars = 0

    for idx, msg in enumerate(litellm_messages):
        if idx not in collapsible:
            result.append(msg)
            continue

        content = msg.get("content")
        if (
            not isinstance(content, str)
            or len(content) < min_chars_to_collapse
            or _COMPACT_MARKER in content
        ):
            result.append(msg)
            continue

        tool_name = msg.get("name") or "tool"
        preview_lines = [ln.strip() for ln in content.splitlines() if ln.strip()][:2]
        preview = " | ".join(preview_lines)[:220]
        compact_body = (
            f"{_COMPACT_MARKER}{tool_name}，原始 {len(content)} 字符；如需全文可重新调用读取]\n"
            f"摘要预览：{preview}"
        )
        if len(compact_body) >= len(content):
            result.append(msg)
            continue

        saved_chars += len(content) - len(compact_body)
        new_msg = dict(msg)
        new_msg["content"] = compact_body
        result.append(new_msg)

    return result, saved_chars
