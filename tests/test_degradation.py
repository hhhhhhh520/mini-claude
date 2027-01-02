"""Tests for degradation strategies."""

import pytest
from datetime import datetime

from mini_claude.agent.degradation import (
    DegradationType,
    DegradationEvent,
    DegradationHistory,
    ExponentialBackoff,
    ToolDegradation,
    DegradationManager,
)


# =============================================================================
# ExponentialBackoff Tests
# =============================================================================


class TestExponentialBackoff:
    """Tests for ExponentialBackoff class."""

    def test_initial_state(self):
        """Test initial state."""
        backoff = ExponentialBackoff({"max_retries": 3})

        assert backoff.current_attempt == 0
        assert backoff.should_retry() is True

    def test_calculate_delay(self):
        """Test delay calculation."""
        backoff = ExponentialBackoff(
            {
                "initial_delay": 1.0,
                "max_delay": 30.0,
                "exponential_base": 2,
                "jitter": False,
            }
        )

        assert backoff.calculate_delay(0) == 1.0
        assert backoff.calculate_delay(1) == 2.0
        assert backoff.calculate_delay(2) == 4.0
        assert backoff.calculate_delay(10) == 30.0  # Capped at max_delay

    def test_calculate_delay_with_jitter(self):
        """Test delay calculation with jitter."""
        backoff = ExponentialBackoff(
            {
                "initial_delay": 1.0,
                "jitter": True,
            }
        )

        # With jitter, delay should be between 0.5x and 1.5x
        for _ in range(10):
            delay = backoff.calculate_delay(0)
            assert 0.5 <= delay <= 1.5

    @pytest.mark.asyncio
    async def test_wait(self):
        """Test async wait."""
        backoff = ExponentialBackoff(
            {
                "max_retries": 2,
                "initial_delay": 0.01,  # Fast for testing
                "jitter": False,
            }
        )

        delay = await backoff.wait()
        assert delay == 0.01
        assert backoff.current_attempt == 1

        delay = await backoff.wait()
        assert delay == 0.02
        assert backoff.current_attempt == 2

    @pytest.mark.asyncio
    async def test_wait_exceeds_max_retries(self):
        """Test that wait raises error after max retries."""
        backoff = ExponentialBackoff(
            {
                "max_retries": 1,
                "initial_delay": 0.01,
            }
        )

        # First wait (attempt 0)
        await backoff.wait()
        # Second wait (attempt 1)
        await backoff.wait()
        # Third wait should fail (attempt 2 > max_retries=1)
        with pytest.raises(RuntimeError, match="Max retries"):
            await backoff.wait()

    def test_reset(self):
        """Test reset."""
        backoff = ExponentialBackoff({"max_retries": 3})

        backoff._current_attempt = 2
        backoff.reset()

        assert backoff.current_attempt == 0

    def test_iterator(self):
        """Test using as iterator."""
        backoff = ExponentialBackoff({"max_retries": 2, "jitter": False})

        # Reset and iterate
        backoff.reset()
        attempts = list(backoff)
        # max_retries=2 means attempts 0, 1, 2 (3 total)
        assert len(attempts) == 3
        assert attempts == [0, 1, 2]


# =============================================================================
# ToolDegradation Tests
# =============================================================================


class TestToolDegradation:
    """Tests for ToolDegradation class."""

    def test_initial_state(self):
        """Test initial state."""
        degr = ToolDegradation()

        assert degr.should_skip("web_search") is False
        assert degr.get_disabled_tools() == []

    def test_record_failure(self):
        """Test recording tool failures."""
        degr = ToolDegradation({"max_failures": 2})

        degr.record_failure("web_search", "API error")
        assert degr.should_skip("web_search") is False

        degr.record_failure("web_search", "API error")
        assert degr.should_skip("web_search") is True
        assert "web_search" in degr.get_disabled_tools()

    def test_record_success(self):
        """Test recording tool success."""
        degr = ToolDegradation({"max_failures": 2})

        degr.record_failure("web_search", "Error")
        degr.record_failure("web_search", "Error")
        assert degr.should_skip("web_search") is True

        degr.record_success("web_search")
        assert degr.should_skip("web_search") is False

    def test_get_replacement(self):
        """Test tool replacement."""
        degr = ToolDegradation(
            {
                "replacements": {
                    "web_search": "web_fetch",
                }
            }
        )

        assert degr.get_replacement("web_search") == "web_fetch"
        assert degr.get_replacement("unknown_tool") is None

    def test_failure_stats(self):
        """Test failure statistics."""
        degr = ToolDegradation()

        degr.record_failure("web_search", "Error 1")
        degr.record_failure("web_search", "Error 2")
        degr.record_failure("run_command", "Error 3")

        stats = degr.get_failure_stats()
        assert stats["web_search"] == 2
        assert stats["run_command"] == 1

    def test_reset_single_tool(self):
        """Test resetting single tool."""
        degr = ToolDegradation({"max_failures": 1})

        degr.record_failure("web_search", "Error")
        degr.record_failure("run_command", "Error")

        degr.reset("web_search")

        assert degr.should_skip("web_search") is False
        assert degr.should_skip("run_command") is True

    def test_reset_all(self):
        """Test resetting all tools."""
        degr = ToolDegradation({"max_failures": 1})

        degr.record_failure("web_search", "Error")
        degr.record_failure("run_command", "Error")

        degr.reset()

        assert degr.get_disabled_tools() == []

    def test_auto_reset(self):
        """Test auto-reset after timeout."""
        degr = ToolDegradation(
            {
                "max_failures": 1,
                "reset_after_seconds": 0.1,
            }
        )

        degr.record_failure("web_search", "Error")
        assert degr.should_skip("web_search") is True

        import time

        time.sleep(0.15)

        assert degr.should_skip("web_search") is False


# =============================================================================
# DegradationManager Tests
# =============================================================================


class TestDegradationManager:
    """Tests for DegradationManager class."""

    def test_initial_state(self):
        """Test initial state."""
        manager = DegradationManager(
            {
                "backoff": {"max_retries": 3},
                "tool": {"max_failures": 3},
            }
        )

        status = manager.get_status()

        assert status["enabled"] is True
        assert status["backoff"]["max_retries"] == 3
        assert status["tool"]["disabled"] == []

    def test_disabled(self):
        """Test disabled manager."""
        manager = DegradationManager({"enabled": False})

        assert manager.enabled is False

    def test_reset_all(self):
        """Test resetting all strategies."""
        manager = DegradationManager({"tool": {"max_failures": 1}})

        manager.tool.record_failure("web_search", "Error")
        assert manager.tool.should_skip("web_search") is True

        manager.reset_all()
        assert manager.tool.should_skip("web_search") is False

    def test_get_history(self):
        """Test getting combined history."""
        manager = DegradationManager({"tool": {"max_failures": 1}})

        manager.tool.record_failure("web_search", "Error")
        manager.tool.record_failure("web_search", "Error")

        history = manager.get_history()

        assert len(history) >= 1
        assert all(e.type == DegradationType.TOOL for e in history)


# =============================================================================
# DegradationHistory Tests
# =============================================================================


class TestDegradationHistory:
    """Tests for DegradationHistory class."""

    def test_add_event(self):
        """Test adding events."""
        history = DegradationHistory(max_events=5)

        for i in range(10):
            history.add(
                DegradationEvent(
                    type=DegradationType.TOOL,
                    timestamp=datetime.now(),
                    from_value=f"tool_{i}",
                    to_value="disabled",
                    reason="test",
                )
            )

        assert len(history.events) == 5  # Max 5 events
        assert history.events[0].from_value == "tool_5"  # Oldest kept

    def test_get_recent(self):
        """Test getting recent events."""
        history = DegradationHistory()

        for i in range(5):
            history.add(
                DegradationEvent(
                    type=DegradationType.TOOL,
                    timestamp=datetime.now(),
                    from_value=f"tool_{i}",
                    to_value="disabled",
                    reason="test",
                )
            )

        recent = history.get_recent(3)
        assert len(recent) == 3
        assert recent[0].from_value == "tool_2"

    def test_get_by_type(self):
        """Test filtering by type."""
        history = DegradationHistory()

        history.add(
            DegradationEvent(
                type=DegradationType.CONTEXT,
                timestamp=datetime.now(),
                from_value="0",
                to_value="1",
                reason="test",
            )
        )
        history.add(
            DegradationEvent(
                type=DegradationType.TOOL,
                timestamp=datetime.now(),
                from_value="c",
                to_value="d",
                reason="test",
            )
        )
        history.add(
            DegradationEvent(
                type=DegradationType.CONTEXT,
                timestamp=datetime.now(),
                from_value="1",
                to_value="2",
                reason="test",
            )
        )

        context_events = history.get_by_type(DegradationType.CONTEXT)
        assert len(context_events) == 2

        tool_events = history.get_by_type(DegradationType.TOOL)
        assert len(tool_events) == 1


# =============================================================================
# Integration Tests
# =============================================================================


class TestIntegration:
    """Integration tests for degradation strategies."""

    @pytest.mark.asyncio
    async def test_full_degradation_flow(self):
        """Test complete degradation flow."""
        manager = DegradationManager(
            {
                "backoff": {
                    "max_retries": 1,
                    "initial_delay": 0.01,
                },
                "tool": {
                    "max_failures": 1,
                },
            }
        )

        # Simulate tool failure
        manager.tool.record_failure("web_search", "Rate limit")
        assert manager.tool.should_skip("web_search") is True

        # Check status
        status = manager.get_status()
        assert "web_search" in status["tool"]["disabled"]

        # Reset all
        manager.reset_all()
        status = manager.get_status()
        assert status["tool"]["disabled"] == []
