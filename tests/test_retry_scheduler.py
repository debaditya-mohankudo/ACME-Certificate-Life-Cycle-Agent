"""
Tests for the retry_scheduler node.

These tests verify that the scheduler correctly applies backoff delays
before allowing a retry to proceed.
"""
import time

from agent.nodes.retry_scheduler import RetrySchedulerNode


class TestRetrySchedulerSync:
    """Synchronous retry_scheduler tests."""

    def test_no_scheduled_retry_passes_through(self):
        """If retry_not_before is None, scheduler passes through immediately."""
        state = {"retry_not_before": None}
        result = RetrySchedulerNode().run(state)
        assert result == {}

    def test_past_retry_time_doesnt_wait(self):
        """If retry_not_before is in the past, scheduler proceeds immediately."""
        past_time = time.time() - 10  # 10 seconds ago
        state = {"retry_not_before": past_time}

        start = time.time()
        result = RetrySchedulerNode().run(state)
        elapsed = time.time() - start

        assert result == {"retry_not_before": None}
        assert elapsed < 0.5  # Should be nearly instant

    def test_future_retry_time_waits(self):
        """If retry_not_before is in the future, scheduler waits."""
        wait_duration = 0.5  # 500ms
        future_time = time.time() + wait_duration
        state = {"retry_not_before": future_time}

        start = time.time()
        result = RetrySchedulerNode().run(state)
        elapsed = time.time() - start

        assert result == {"retry_not_before": None}
        assert elapsed >= wait_duration
        assert elapsed < wait_duration + 0.2  # Allow 200ms tolerance

    def test_clears_retry_not_before(self):
        """After applying backoff, retry_not_before is cleared from state."""
        past_time = time.time() - 1
        state = {"retry_not_before": past_time}
        result = RetrySchedulerNode().run(state)
        assert result["retry_not_before"] is None

    def test_long_backoff(self):
        """Test with longer backoff duration (1 second)."""
        wait_duration = 1.0
        future_time = time.time() + wait_duration
        state = {"retry_not_before": future_time}

        start = time.time()
        result = RetrySchedulerNode().run(state)
        elapsed = time.time() - start

        assert elapsed >= wait_duration
        assert elapsed < wait_duration + 0.3


class TestRetrySchedulerIntegration:
    """Integration tests with agent state."""

    def test_retry_scheduler_with_error_handler_state(self):
        """Test scheduler with state produced by error_handler."""
        # Simulate error_handler output
        import time as time_module
        now = time_module.time()

        state = {
            "current_domain": "api.example.com",
            "retry_count": 1,
            "retry_delay_seconds": 5,
            "retry_not_before": now + 0.2,  # 200ms wait
        }

        start = time_module.time()
        result = RetrySchedulerNode().run(state)
        elapsed = time_module.time() - start

        assert result["retry_not_before"] is None
        assert elapsed >= 0.2
