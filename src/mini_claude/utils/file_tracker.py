"""会话级文件读写快照追踪器（防止模型盲目覆盖用户或外部进程刚改过的文件）。

对齐 Claude Code 的文件新鲜度守卫（Stale File Guard）：
- `read_file` / `write_file` / `edit_file` / `force_write` 成功后登记磁盘快照 (mtime_ns, size, sha256)；
- 后续 `edit_file` 修改同一文件前比对当前磁盘内容：若自上次读取后被外部改动（例如用户刚在 IDE
  保存或格式化工具改写），拒绝编辑并要求模型重新 `read_file`，杜绝静默覆盖；
- 未曾读取过的路径默认放行以兼容无状态工具单测与脚本调用（仅对已读文件触发外部漂移拦截）。
"""

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import threading
from typing import Dict, Optional


@dataclass(frozen=True)
class FileSnapshot:
    mtime_ns: int
    size: int
    sha256: str


class FileReadTracker:
    """线程安全的会话文件快照表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshots: Dict[str, FileSnapshot] = {}

    @staticmethod
    def _canonical(path: str) -> str:
        try:
            return os.path.normcase(str(Path(path).resolve()))
        except OSError:
            return os.path.normcase(os.path.abspath(path))

    @staticmethod
    def _capture(path: str) -> Optional[FileSnapshot]:
        try:
            st = os.stat(path)
            data = Path(path).read_bytes()
            digest = hashlib.sha256(data).hexdigest()
            return FileSnapshot(mtime_ns=st.st_mtime_ns, size=st.st_size, sha256=digest)
        except OSError:
            return None

    def record(self, path: str) -> None:
        snap = self._capture(path)
        if snap is None:
            return
        key = self._canonical(path)
        with self._lock:
            self._snapshots[key] = snap

    def has_read(self, path: str) -> bool:
        key = self._canonical(path)
        with self._lock:
            return key in self._snapshots

    def check_external_modification(self, path: str) -> Optional[str]:
        """检查已读文件是否在会话外部被改动；未改动或未登记过返回 None，漂移则返回错误说明。"""
        key = self._canonical(path)
        with self._lock:
            recorded = self._snapshots.get(key)
        if recorded is None:
            return None

        current = self._capture(path)
        if current is None:
            return (
                f"File '{os.path.basename(path)}' no longer exists or is unreadable since last read. "
                "Please inspect the workspace before editing."
            )

        # 快速路径：mtime 与 size 均一致，说明未变动
        if current.mtime_ns == recorded.mtime_ns and current.size == recorded.size:
            return None

        # 精确路径：mtime 变了但内容哈希一致（如 touch），不算外部内容冲突
        if current.sha256 == recorded.sha256:
            with self._lock:
                self._snapshots[key] = current
            return None

        return (
            f"File '{os.path.basename(path)}' was modified externally since it was last read. "
            "Please call read_file again to inspect the latest content before editing."
        )

    def clear(self) -> None:
        with self._lock:
            self._snapshots.clear()


_tracker = FileReadTracker()


def get_file_tracker() -> FileReadTracker:
    return _tracker


def record_file_snapshot(path: str) -> None:
    _tracker.record(path)


def check_external_modification(path: str) -> Optional[str]:
    return _tracker.check_external_modification(path)


def reset_file_tracker() -> None:
    _tracker.clear()
