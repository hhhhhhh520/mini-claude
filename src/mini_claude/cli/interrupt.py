"""REPL 回合运行期 Esc 紧急中断监听（对齐 Claude Code 按 Esc 急停体验）。

设计要点：
- 仅在真实交互终端（stdin.isatty()）启用，CI / 管道 / 非 TTY 单测环境自动静默无副作用；
- Windows 走 `msvcrt.kbhit()` / `msvcrt.getwch()` 非阻塞检测 `\\x1b`，跳过方向键/功能键的
  双字节扫描码（`\\x00`/`\\xe0`）及 VT 转义序列（`\\x1b[`/`\\x1bO`），避免误触发；
- POSIX 走 `termios` + `tty.setcbreak` + 非阻塞 `select`，退出或暂停时无条件恢复终端属性；
- 提供 `pause_escape_monitor()` 上下文管理器供原地审批弹窗（`approval.py`）使用，确保
  `y/a/n` 输入期间不会与 Esc 监听器争抢 stdin。
"""

import asyncio
from contextlib import asynccontextmanager, contextmanager
import os
import sys
from typing import AsyncIterator, Callable, Iterator, List, Optional

_pause_depth = 0
_pause_callbacks: List[Callable[[bool], None]] = []


def is_escape_monitor_paused() -> bool:
    """当前 Esc 监听器是否处于暂停状态（例如原地审批弹窗正在读取用户输入）。"""
    return _pause_depth > 0


@contextmanager
def pause_escape_monitor() -> Iterator[None]:
    """临时暂停 Esc 监听（并在 POSIX 下恢复终端常规模式），离开时自动恢复。"""
    global _pause_depth
    was_paused = _pause_depth > 0
    _pause_depth += 1
    if not was_paused:
        for cb in list(_pause_callbacks):
            try:
                cb(True)
            except Exception:
                pass
    try:
        yield
    finally:
        _pause_depth = max(0, _pause_depth - 1)
        if _pause_depth == 0:
            for cb in list(_pause_callbacks):
                try:
                    cb(False)
                except Exception:
                    pass


def _is_interactive_stdin() -> bool:
    try:
        return sys.stdin is not None and bool(sys.stdin.isatty())
    except Exception:
        return False


class EscapeMonitor:
    """单回合 Esc 监听器状态载体。"""

    def __init__(self) -> None:
        self.triggered_by_esc: bool = False
        self.triggered_by_ctrl_c: bool = False


async def _watch_injected_reader(
    task: asyncio.Task,
    monitor: EscapeMonitor,
    key_reader: Callable[[], Optional[str]],
    poll_interval: float,
) -> None:
    """使用注入式非阻塞读键器（主要用于跨平台单元测试）。"""
    while not task.done():
        if not is_escape_monitor_paused():
            ch = key_reader()
            if ch == "\x1b":
                monitor.triggered_by_esc = True
                task.cancel()
                return
            if ch == "\x03":
                monitor.triggered_by_ctrl_c = True
                task.cancel()
                return
        await asyncio.sleep(poll_interval)


async def _watch_windows_msvcrt(
    task: asyncio.Task,
    monitor: EscapeMonitor,
    poll_interval: float,
) -> None:
    """Windows 控制台非阻塞 Esc 监听。"""
    import msvcrt

    while not task.done():
        if not is_escape_monitor_paused():
            while not task.done() and not is_escape_monitor_paused() and msvcrt.kbhit():
                ch = msvcrt.getwch()
                # 方向键/功能键返回双字节扫描码（首字节 \x00 或 \xe0），消费后续字节避免残留
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                if ch == "\x1b":
                    # 短等 20ms 区分独立 Esc 与 VT 转义序列（如 \x1b[A 方向键）
                    await asyncio.sleep(0.02)
                    if msvcrt.kbhit():
                        nxt = msvcrt.getwch()
                        if nxt in ("[", "O"):
                            # 排空该转义序列剩余字符
                            for _ in range(8):
                                if not msvcrt.kbhit():
                                    break
                                tail = msvcrt.getwch()
                                if tail.isalpha() or tail == "~":
                                    break
                            continue
                    monitor.triggered_by_esc = True
                    task.cancel()
                    return
                if ch == "\x03":
                    monitor.triggered_by_ctrl_c = True
                    task.cancel()
                    return
        await asyncio.sleep(poll_interval)


async def _watch_posix_tty(
    task: asyncio.Task,
    monitor: EscapeMonitor,
    poll_interval: float,
) -> None:
    """POSIX 终端 cbreak + 非阻塞 select 监听 Esc（暂停或退出必还原 termios）。"""
    import select
    import termios
    import tty

    try:
        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
    except Exception:
        return

    in_cbreak = False

    def _enter_cbreak() -> None:
        nonlocal in_cbreak
        if not in_cbreak:
            try:
                tty.setcbreak(fd)
                in_cbreak = True
            except Exception:
                pass

    def _restore_tty() -> None:
        nonlocal in_cbreak
        if in_cbreak:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
            except Exception:
                pass
            in_cbreak = False

    def _on_pause_change(paused: bool) -> None:
        if paused:
            _restore_tty()
        elif not task.done():
            _enter_cbreak()

    _pause_callbacks.append(_on_pause_change)
    if not is_escape_monitor_paused():
        _enter_cbreak()

    try:
        while not task.done():
            if not is_escape_monitor_paused():
                _enter_cbreak()
                try:
                    ready, _, _ = select.select([fd], [], [], 0.0)
                except (OSError, ValueError):
                    return
                if ready:
                    try:
                        raw = os.read(fd, 1)
                    except OSError:
                        return
                    if raw == b"\x1b":
                        # 等待 25ms 区分独立 Esc 与方向键/功能键转义序列
                        try:
                            more, _, _ = select.select([fd], [], [], 0.025)
                        except (OSError, ValueError):
                            more = []
                        if more:
                            try:
                                nxt = os.read(fd, 1)
                            except OSError:
                                nxt = b""
                            if nxt in (b"[", b"O"):
                                for _ in range(8):
                                    m2, _, _ = select.select([fd], [], [], 0.005)
                                    if not m2:
                                        break
                                    tail = os.read(fd, 1)
                                    if tail and (tail.isalpha() or tail == b"~"):
                                        break
                                continue
                        monitor.triggered_by_esc = True
                        task.cancel()
                        return
            await asyncio.sleep(poll_interval)
    finally:
        if _on_pause_change in _pause_callbacks:
            _pause_callbacks.remove(_on_pause_change)
        _restore_tty()


@asynccontextmanager
async def watch_task_for_escape(
    task: asyncio.Task,
    *,
    poll_interval: float = 0.05,
    key_reader: Optional[Callable[[], Optional[str]]] = None,
) -> AsyncIterator[EscapeMonitor]:
    """在 `task` 运行期间监听 Esc 键，按下即取消 `task` 并在退出时彻底清理监听器。"""
    monitor = EscapeMonitor()
    watcher: Optional[asyncio.Task] = None

    if key_reader is not None:
        watcher = asyncio.create_task(
            _watch_injected_reader(task, monitor, key_reader, poll_interval)
        )
    elif _is_interactive_stdin():
        if os.name == "nt":
            watcher = asyncio.create_task(_watch_windows_msvcrt(task, monitor, poll_interval))
        else:
            watcher = asyncio.create_task(_watch_posix_tty(task, monitor, poll_interval))

    try:
        yield monitor
    finally:
        if watcher is not None and not watcher.done():
            watcher.cancel()
            try:
                await watcher
            except BaseException:
                pass
