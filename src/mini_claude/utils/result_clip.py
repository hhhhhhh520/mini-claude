"""工具结果尺寸上限与超大输出落盘（context 卫生）。

本体对每个工具设 maxResultSizeChars，超大输出整体截断——防止一次失控的
list_dir/cat 把 context 吃满。act（execute_single_tool）与 ask（run_single）
两条执行链统一走这里。

升级策略：
- 默认（spill_to_file=False）：保持保头去尾 + 尾注截断（完全兼容既有契约）；
- 运行时（spill_to_file=True 且 max_chars >= 600）：
  将完整原始输出落盘到 `<workspace>/.mini-claude/tool-outputs/`，正文保留头 70% + 尾 20%
  （同时看见结构开头与 pytest/traceback 末尾报错），并在尾注附上精确路径与总行数，
  方便模型按需调用 `read_file(path=..., start_line=..., end_line=...)` 分段查看。
"""

from pathlib import Path
import re
import tempfile
import time
import uuid

from ..config.settings import settings

# 截断注记的固定开销预留
_NOTE_RESERVE = 120
_SPILL_NOTE_RESERVE = 260


def _spill_raw_output(text: str, tool_name: str = "") -> str:
    """将超长原始工具输出落盘到会话临时输出目录，失败返回空串。"""
    safe_tool = re.sub(r"[^A-Za-z0-9_-]", "_", tool_name or "tool")[:24]
    filename = f"{int(time.time())}_{safe_tool}_{uuid.uuid4().hex[:8]}.txt"
    candidates = []
    ws = getattr(settings, "workspace_root", "")
    if ws and Path(ws).is_dir():
        candidates.append(Path(ws) / ".mini-claude" / "tool-outputs")
    candidates.append(Path(tempfile.gettempdir()) / "mini_claude_tool_outputs")

    for target_dir in candidates:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = target_dir / filename
            out_path.write_text(text, encoding="utf-8", errors="replace")
            return str(out_path)
        except OSError:
            continue
    return ""


def clip_tool_result(
    text: str,
    max_chars: int = None,
    *,
    spill_to_file: bool = False,
    tool_name: str = "",
) -> str:
    """超限截断工具结果，尾部加截断注记；开启 spill_to_file 时保留头尾预览并落盘全文。

    Args:
        text: 原始工具输出
        max_chars: 上限；None 时读 settings.tool_result_max_chars
        spill_to_file: 是否把完整输出落盘以便分段读取
        tool_name: 产生输出的工具名（用于落盘文件命名）

    Returns:
        原文（未超限）或 截断文本 + 注记
    """
    if text is None:
        return ""
    if max_chars is None:
        max_chars = getattr(settings, "tool_result_max_chars", 24000)
    if len(text) <= max_chars:
        return text

    if spill_to_file and max_chars >= 600:
        spill_path = _spill_raw_output(text, tool_name=tool_name)
        total_lines = text.count("\n") + 1
        spill_hint = (
            f"完整输出已保存至 `{spill_path}`（共 {total_lines} 行），"
            "可用 read_file(path=..., start_line=..., end_line=...) 分段读取。"
            if spill_path
            else "如需其余部分，请缩小查询范围或分段获取。"
        )
        # 动态计算注记长度，确保输出严格 <= max_chars（长 Windows 路径下也幂等，不二次触发落盘）
        sample_note = (
            f"\n\n[...输出已截断：原始 {len(text)} 字符 / {total_lines} 行，"
            f"保留头 {max_chars} + 尾 {max_chars} 字符。{spill_hint}...]\n\n"
        )
        reserve = min(max(_SPILL_NOTE_RESERVE, len(sample_note) + 16), max(max_chars // 2, 0))
        keep_total = max(max_chars - reserve, 0)
        head_keep = int(keep_total * 0.72)
        tail_keep = max(keep_total - head_keep, 0)
        head = text[:head_keep]
        tail = text[-tail_keep:] if tail_keep > 0 else ""
        return (
            f"{head}\n\n"
            f"[...输出已截断：原始 {len(text)} 字符 / {total_lines} 行，保留头 {head_keep} + 尾 {tail_keep} 字符。"
            f"{spill_hint}...]\n\n"
            f"{tail}"
        )

    # 注记本身有长度：预留量取注记长度与上限一半的较小者，极小上限时
    # 保住前半内容（keep 至少不为 0）
    reserve = min(_NOTE_RESERVE, max(max_chars // 2, 0))
    keep = max(max_chars - reserve, 0)
    return (
        text[:keep]
        + f"\n\n[...输出已截断：原始 {len(text)} 字符，仅保留前 {keep} 字符。"
        + "如需其余部分，请缩小查询范围或分段获取...]"
    )
