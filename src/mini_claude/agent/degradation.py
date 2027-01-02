"""Degradation strategies for agent reliability.

This module implements active degradation strategies:
1. ExponentialBackoff: Retry with exponential backoff and jitter
2. ToolDegradation: Skip or replace repeatedly failing tools
"""

import asyncio
import random
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from mini_claude.utils.logger import get_logger

logger = get_logger(__name__)


class DegradationType(str, Enum):
    """Types of degradation events."""

    TOOL = "tool"
    CONTEXT = "context"


@dataclass
class DegradationEvent:
    """Record of a degradation event."""

    type: DegradationType
    timestamp: datetime
    from_value: str
    to_value: str
    reason: str
    success: Optional[bool] = None


@dataclass
class DegradationHistory:
    """History of all degradation events."""

    events: List[DegradationEvent] = field(default_factory=list)
    max_events: int = 100

    def add(self, event: DegradationEvent) -> None:
        self.events.append(event)
        if len(self.events) > self.max_events:
            self.events = self.events[-self.max_events :]

    def get_recent(self, count: int = 10) -> List[DegradationEvent]:
        return self.events[-count:]

    def get_by_type(self, dtype: DegradationType) -> List[DegradationEvent]:
        return [e for e in self.events if e.type == dtype]


class ExponentialBackoff:
    """Exponential backoff retry strategy with jitter."""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        config = config or {}
        self.max_retries = config.get("max_retries", 3)
        self.initial_delay = config.get("initial_delay", 1.0)
        self.max_delay = config.get("max_delay", 30.0)
        self.exponential_base = config.get("exponential_base", 2)
        self.jitter = config.get("jitter", True)

        self._current_attempt = 0
        self._total_retries = 0

    @property
    def current_attempt(self) -> int:
        return self._current_attempt

    @property
    def total_retries(self) -> int:
        return self._total_retries

    def calculate_delay(self, attempt: int) -> float:
        delay = self.initial_delay * (self.exponential_base**attempt)
        delay = min(delay, self.max_delay)
        if self.jitter:
            delay = delay * (0.5 + random.random())
        return delay

    def should_retry(self) -> bool:
        return self._current_attempt <= self.max_retries

    async def wait(self) -> float:
        if self._current_attempt > self.max_retries:
            raise RuntimeError(f"Max retries ({self.max_retries}) exceeded")

        delay = self.calculate_delay(self._current_attempt)
        self._current_attempt += 1
        self._total_retries += 1

        logger.debug("Backoff wait", attempt=self._current_attempt, delay=delay)
        await asyncio.sleep(delay)
        return delay

    def reset(self) -> None:
        self._current_attempt = 0

    def __iter__(self):
        self.reset()
        return self

    def __next__(self) -> int:
        if self.should_retry():
            attempt = self._current_attempt
            self._current_attempt += 1
            return attempt
        raise StopIteration


class ToolDegradation:
    """Tool failure tracking and temporary disablement after repeated failures."""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        config = config or {}
        self.max_failures = config.get("max_failures", 3)
        self.reset_after_seconds = config.get("reset_after_seconds", 600)
        self.replacements = config.get(
            "replacements",
            {
                "web_search": "web_fetch",
                "run_command": "run_background",
            },
        )

        self._failure_counts: Dict[str, int] = {}
        self._last_failure_time: Dict[str, float] = {}
        self._disabled_tools: set = set()
        self.history = DegradationHistory()

    def record_failure(self, tool: str, reason: str) -> None:
        self._failure_counts[tool] = self._failure_counts.get(tool, 0) + 1
        self._last_failure_time[tool] = time.time()

        logger.warning(
            "Tool failure recorded",
            tool=tool,
            reason=reason,
            failure_count=self._failure_counts[tool],
        )

        if self._failure_counts[tool] >= self.max_failures:
            self._disabled_tools.add(tool)
            self.history.add(
                DegradationEvent(
                    type=DegradationType.TOOL,
                    timestamp=datetime.now(),
                    from_value=tool,
                    to_value="disabled",
                    reason=f"Failed {self._failure_counts[tool]} times: {reason}",
                )
            )
            logger.warning(
                "Tool disabled due to failures",
                tool=tool,
                failure_count=self._failure_counts[tool],
            )

    def record_success(self, tool: str) -> None:
        self._failure_counts[tool] = 0
        self._disabled_tools.discard(tool)

    def should_skip(self, tool: str) -> bool:
        if tool in self._last_failure_time:
            if time.time() - self._last_failure_time[tool] > self.reset_after_seconds:
                self._failure_counts[tool] = 0
                self._disabled_tools.discard(tool)
        return tool in self._disabled_tools

    def get_replacement(self, tool: str) -> Optional[str]:
        return self.replacements.get(tool)

    def get_disabled_tools(self) -> List[str]:
        return list(self._disabled_tools)

    def get_failure_stats(self) -> Dict[str, int]:
        return self._failure_counts.copy()

    def reset(self, tool: Optional[str] = None) -> None:
        if tool:
            self._failure_counts.pop(tool, None)
            self._last_failure_time.pop(tool, None)
            self._disabled_tools.discard(tool)
        else:
            self._failure_counts.clear()
            self._last_failure_time.clear()
            self._disabled_tools.clear()


class DegradationManager:
    """Central manager for backoff and tool degradation."""

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        config = config or {}
        self.enabled = config.get("enabled", True)
        self.backoff = ExponentialBackoff(config.get("backoff", {}))
        self.tool = ToolDegradation(config.get("tool", {}))

    def get_history(self) -> List[DegradationEvent]:
        return sorted(self.tool.history.events, key=lambda e: e.timestamp)

    def reset_all(self) -> None:
        self.backoff.reset()
        self.tool.reset()

    def get_status(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "backoff": {
                "current_attempt": self.backoff.current_attempt,
                "max_retries": self.backoff.max_retries,
            },
            "tool": {
                "disabled": self.tool.get_disabled_tools(),
                "failure_stats": self.tool.get_failure_stats(),
            },
        }
