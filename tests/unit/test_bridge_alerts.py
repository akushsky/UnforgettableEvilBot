"""Unit tests for the bridge metrics monitor (app/core/bridge_alerts.py)."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.core.bridge_alerts import BridgeAlertMonitor, parse_metrics
from config.settings import settings


def exposition(
    undecryptable: int = 0,
    history: int = 0,
    reconnects: int = 0,
    outbox: int = 0,
    user_id: str = "1",
) -> str:
    """Build a bridge-style Prometheus exposition for one user."""
    return f"""# HELP bridge_messages_skipped_total Messages skipped before delivery
# TYPE bridge_messages_skipped_total counter
bridge_messages_skipped_total{{reason="undecryptable",user_id="{user_id}"}} {undecryptable}
bridge_messages_skipped_total{{reason="history",user_id="{user_id}"}} {history}
# HELP bridge_outbox_pending Pending outbox messages
# TYPE bridge_outbox_pending gauge
bridge_outbox_pending{{user_id="{user_id}"}} {outbox}
# HELP bridge_reconnects_total Client reconnects
# TYPE bridge_reconnects_total counter
bridge_reconnects_total{{user_id="{user_id}"}} {reconnects}
"""


def _mock_db_cm(mock_db):
    """Context manager that yields mock_db, like get_db_session."""

    @contextmanager
    def _cm():
        yield mock_db

    return _cm


@pytest.fixture
def admin_recipient():
    """Patch the admin-recipient lookup used by _notify_admin.

    Returns a Mock telegram service; the monitor under test is wired to it.
    """
    mock_db = Mock()
    admin = Mock()
    admin.telegram_channel_id = "admin-channel"
    user_repo = Mock()
    user_repo.get_by_id = Mock(return_value=admin)
    factory = Mock()
    factory.get_user_repository = Mock(return_value=user_repo)

    with (
        patch(
            "app.core.bridge_alerts.get_db_session",
            side_effect=lambda: _mock_db_cm(mock_db)(),
        ),
        patch("app.core.bridge_alerts.repository_factory", factory),
    ):
        telegram = Mock()
        telegram.send_notification = AsyncMock(return_value=True)
        yield telegram


def make_monitor(responses, telegram, **kwargs) -> BridgeAlertMonitor:
    """BridgeAlertMonitor with a fake bridge and a mock Telegram service."""
    whatsapp = Mock()
    whatsapp.get_metrics_text = AsyncMock(side_effect=responses)
    return BridgeAlertMonitor(
        whatsapp_service=whatsapp, telegram_service=telegram, **kwargs
    )


@pytest.fixture
def openai_counters():
    """Patch the global openai_monitor; returns the mock for mutation."""
    monitor = Mock()
    monitor.metrics = Mock(failed_requests=0, successful_requests=0)
    monitor.recent_requests = []
    with patch("app.core.openai_monitoring.openai_monitor", monitor):
        yield monitor


def ok(text: str) -> dict:
    return {"ok": True, "error": None, "text": text}


def fail(error: str = "connection refused", status_code: int | None = None) -> dict:
    result = {"ok": False, "error": error}
    if status_code is not None:
        result["status_code"] = status_code
    return result


class FakeClock:
    """Monotonic clock the tests move by hand."""

    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestParseMetrics:
    def test_realistic_exposition_with_labels(self):
        samples = parse_metrics(exposition(undecryptable=7, outbox=12))
        assert (
            samples[
                (
                    "bridge_messages_skipped_total",
                    frozenset({("reason", "undecryptable"), ("user_id", "1")}),
                )
            ]
            == 7.0
        )
        assert samples[("bridge_outbox_pending", frozenset({("user_id", "1")}))] == 12.0

    def test_labels_with_commas_and_quotes(self):
        # The bridge escapes quotes inside label values.
        text = "# TYPE weird_metric gauge\n" 'weird_metric{a="x,y\\"z",b="1"} 4\n'
        samples = parse_metrics(text)
        assert samples[("weird_metric", frozenset({("a", 'x,y"z'), ("b", "1")}))] == 4.0

    def test_garbage_input_raises(self):
        with pytest.raises(ValueError):
            parse_metrics("this is not prometheus {{{")


class TestUndecryptableRule:
    async def test_first_poll_baselines_without_alert(self, admin_recipient):
        monitor = make_monitor([ok(exposition(undecryptable=10))], admin_recipient)
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_single_drop_does_not_alert(self, admin_recipient):
        """One drop per poll is normal noise after a re-pair."""
        monitor = make_monitor(
            [ok(exposition(undecryptable=0)), ok(exposition(undecryptable=1))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_below_threshold_no_alert(self, admin_recipient):
        monitor = make_monitor(
            [ok(exposition(undecryptable=10)), ok(exposition(undecryptable=19))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_burst_at_threshold_alerts(self, admin_recipient):
        monitor = make_monitor(
            [ok(exposition(undecryptable=10)), ok(exposition(undecryptable=20))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1
        message = admin_recipient.send_notification.call_args[0][1]
        assert "недешифруемые" in message.lower()
        assert "🔐" in message
        assert "+10" in message

    async def test_no_rise_no_alert(self, admin_recipient):
        monitor = make_monitor(
            [ok(exposition(undecryptable=10)), ok(exposition(undecryptable=10))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_history_reason_ignored(self, admin_recipient):
        """A rise in a non-undecryptable reason never alerts."""
        monitor = make_monitor(
            [
                ok(exposition(undecryptable=0, history=5)),
                ok(exposition(undecryptable=0, history=99)),
            ],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_counter_reset_rebaselines(self, admin_recipient):
        """A value below the baseline (bridge restart) silently re-baselines."""
        monitor = make_monitor(
            [
                ok(exposition(undecryptable=50)),
                ok(exposition(undecryptable=2)),  # restarted: no alert
                ok(exposition(undecryptable=12)),  # +10 vs new baseline: alert
            ],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1

    async def test_drip_across_polls_reaches_threshold(self, admin_recipient):
        """Ten drops of one per poll inside the window add up to an alert."""
        responses = [ok(exposition(undecryptable=0))] + [
            ok(exposition(undecryptable=i)) for i in range(1, 11)
        ]
        monitor = make_monitor(responses, admin_recipient)
        for _ in responses:
            await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1

    async def test_drops_older_than_window_expire(self, admin_recipient):
        """The oldest drop leaves the window before the tenth arrives."""
        clock = FakeClock()
        responses = [ok(exposition(undecryptable=0))] + [
            ok(exposition(undecryptable=i)) for i in range(1, 11)
        ]
        monitor = make_monitor(responses, admin_recipient, clock=clock)
        for _ in responses:
            await monitor.check_once()
            clock.advance(400)
        admin_recipient.send_notification.assert_not_called()

    async def test_quiet_window_resolves_once(self, admin_recipient):
        clock = FakeClock()
        monitor = make_monitor(
            [ok(exposition(undecryptable=0))] + [ok(exposition(undecryptable=10))] * 4,
            admin_recipient,
            clock=clock,
        )
        await monitor.check_once()  # baseline
        await monitor.check_once()  # +10: fires
        assert admin_recipient.send_notification.call_count == 1
        await monitor.check_once()  # still inside the window: quiet
        assert admin_recipient.send_notification.call_count == 1
        clock.advance(3601)
        await monitor.check_once()  # window empty: resolved
        assert admin_recipient.send_notification.call_count == 2
        assert "✅" in admin_recipient.send_notification.call_args[0][1]
        await monitor.check_once()  # no second resolved
        assert admin_recipient.send_notification.call_count == 2

    async def test_threshold_is_configurable(self, admin_recipient):
        with patch.object(settings, "BRIDGE_ALERT_UNDECRYPTABLE_DELTA", 3):
            monitor = make_monitor(
                [ok(exposition(undecryptable=0)), ok(exposition(undecryptable=3))],
                admin_recipient,
            )
            await monitor.check_once()
            await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1


class TestReconnectsRule:
    async def test_delta_below_threshold_no_alert(self, admin_recipient):
        monitor = make_monitor(
            [ok(exposition(reconnects=0)), ok(exposition(reconnects=2))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_delta_at_threshold_alerts(self, admin_recipient):
        monitor = make_monitor(
            [ok(exposition(reconnects=0)), ok(exposition(reconnects=3))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1
        assert (
            "переподключ" in admin_recipient.send_notification.call_args[0][1].lower()
        )

    async def test_reconnect_reset_rebaselines(self, admin_recipient):
        monitor = make_monitor(
            [
                ok(exposition(reconnects=100)),
                ok(exposition(reconnects=0)),  # restart: re-baseline
                ok(exposition(reconnects=2)),  # below threshold: still quiet
            ],
            admin_recipient,
        )
        for _ in range(3):
            await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()


class TestOutboxRule:
    async def test_needs_two_consecutive_polls(self, admin_recipient):
        monitor = make_monitor(
            [
                ok(exposition(outbox=60)),
                ok(exposition(outbox=10)),  # dip resets the streak
                ok(exposition(outbox=60)),
                ok(exposition(outbox=60)),
            ],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1
        assert "очередь" in admin_recipient.send_notification.call_args[0][1].lower()

    async def test_below_threshold_never_alerts(self, admin_recipient):
        monitor = make_monitor(
            [ok(exposition(outbox=49)), ok(exposition(outbox=49))],
            admin_recipient,
        )
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_resolved_once_when_backlog_clears(self, admin_recipient):
        monitor = make_monitor(
            [
                ok(exposition(outbox=60)),
                ok(exposition(outbox=60)),  # fires here
                ok(exposition(outbox=0)),  # resolved
                ok(exposition(outbox=0)),  # no second resolved
            ],
            admin_recipient,
        )
        for _ in range(4):
            await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 2
        resolved = admin_recipient.send_notification.call_args[0][1]
        assert "✅" in resolved

    async def test_threshold_is_configurable(self, admin_recipient):
        with patch.object(settings, "BRIDGE_ALERT_OUTBOX_PENDING", 5):
            monitor = make_monitor(
                [ok(exposition(outbox=6)), ok(exposition(outbox=6))],
                admin_recipient,
            )
            await monitor.check_once()
            await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1


class TestUnreachableRule:
    async def test_n_consecutive_failures_alert_then_resolve(self, admin_recipient):
        monitor = make_monitor(
            [
                fail(),
                fail(),
                fail("boom", status_code=503),  # 3rd strike: alert
                ok(exposition()),  # recovery: resolved
            ],
            admin_recipient,
        )
        for _ in range(2):
            await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1
        assert "недоступен" in admin_recipient.send_notification.call_args[0][1].lower()
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 2
        assert "✅" in admin_recipient.send_notification.call_args[0][1]

    async def test_single_failure_does_not_alert(self, admin_recipient):
        monitor = make_monitor([fail(), ok(exposition())], admin_recipient)
        await monitor.check_once()
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()


class TestCooldownAndDedup:
    async def test_persistent_condition_not_renotified_within_cooldown(
        self, admin_recipient
    ):
        clock = FakeClock()
        monitor = make_monitor(
            [
                ok(exposition(undecryptable=0)),
                ok(exposition(undecryptable=10)),  # fires
                ok(exposition(undecryptable=15)),  # still above, in cooldown
            ],
            admin_recipient,
            cooldown_seconds=3600,
            clock=clock,
        )
        for _ in range(3):
            await monitor.check_once()
            clock.advance(300)
        assert admin_recipient.send_notification.call_count == 1

    async def test_renotify_after_cooldown(self, admin_recipient):
        clock = FakeClock()
        monitor = make_monitor(
            [
                ok(exposition(undecryptable=0)),
                ok(exposition(undecryptable=10)),  # fires
                ok(exposition(undecryptable=20)),  # cooldown over: fires again
            ],
            admin_recipient,
            cooldown_seconds=3600,
            clock=clock,
        )
        await monitor.check_once()
        await monitor.check_once()
        clock.advance(3601)
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 2


class TestNeverRaises:
    async def test_garbage_exposition_does_not_raise(self, admin_recipient):
        monitor = make_monitor(
            [ok("totally {{{ not prometheus"), ok(exposition())],
            admin_recipient,
        )
        await monitor.check_once()  # parse error -> unreachable strike
        assert monitor._unreachable_strikes == 1
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_client_exception_does_not_raise(self, admin_recipient):
        whatsapp = Mock()
        whatsapp.get_metrics_text = AsyncMock(side_effect=RuntimeError("boom"))
        monitor = BridgeAlertMonitor(
            whatsapp_service=whatsapp, telegram_service=admin_recipient
        )
        await monitor.check_once()
        assert monitor._unreachable_strikes == 1
        admin_recipient.send_notification.assert_not_called()

    async def test_run_loop_survives_errors(self, admin_recipient):
        monitor = make_monitor(
            [fail(), ok(exposition())], admin_recipient, interval_seconds=0
        )
        # Two iterations then stop.
        original_check = monitor.check_once
        calls = 0

        async def wrapped():
            nonlocal calls
            calls += 1
            await original_check()
            if calls >= 2:
                monitor.stop()

        monitor.check_once = wrapped
        await monitor.run()
        assert calls == 2


class TestOpenAIFailureRule:
    async def test_first_poll_baselines_without_alert(
        self, admin_recipient, openai_counters
    ):
        openai_counters.metrics.failed_requests = 20
        monitor = make_monitor([ok(exposition())], admin_recipient)
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_delta_below_threshold_no_alert(
        self, admin_recipient, openai_counters
    ):
        monitor = make_monitor([ok(exposition())] * 2, admin_recipient)
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 4
        await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_delta_at_threshold_alerts(self, admin_recipient, openai_counters):
        openai_counters.recent_requests.append(
            {
                "success": False,
                "error": "insufficient_quota: balance is empty",
            }
        )
        monitor = make_monitor([ok(exposition())] * 2, admin_recipient)
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1
        message = admin_recipient.send_notification.call_args[0][1]
        assert "+5" in message
        assert "insufficient_quota" in message

    async def test_cooldown_suppresses_repeat(self, admin_recipient, openai_counters):
        monitor = make_monitor(
            [ok(exposition())] * 3, admin_recipient, cooldown_seconds=3600
        )
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 11
        await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1

    async def test_resolved_once_when_requests_succeed(
        self, admin_recipient, openai_counters
    ):
        monitor = make_monitor([ok(exposition())] * 4, admin_recipient)
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()  # fires
        openai_counters.metrics.successful_requests = 1
        await monitor.check_once()  # delta 0, successes grew: resolved
        openai_counters.metrics.successful_requests = 2
        await monitor.check_once()  # no second resolved
        assert admin_recipient.send_notification.call_count == 2
        resolved = admin_recipient.send_notification.call_args[0][1]
        assert "✅" in resolved

    async def test_no_resolved_without_new_successes(
        self, admin_recipient, openai_counters
    ):
        monitor = make_monitor([ok(exposition())] * 3, admin_recipient)
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()  # fires
        await monitor.check_once()  # delta 0, nothing succeeded: quiet
        assert admin_recipient.send_notification.call_count == 1

    async def test_counter_reset_rebaselines(self, admin_recipient, openai_counters):
        openai_counters.metrics.failed_requests = 10
        monitor = make_monitor([ok(exposition())] * 4, admin_recipient)
        await monitor.check_once()  # baseline 10
        openai_counters.metrics.failed_requests = 2
        await monitor.check_once()  # reset: silent re-baseline
        openai_counters.metrics.failed_requests = 4
        await monitor.check_once()  # +2 vs new baseline: still quiet
        admin_recipient.send_notification.assert_not_called()
        openai_counters.metrics.failed_requests = 9
        await monitor.check_once()  # +5: alert
        assert admin_recipient.send_notification.call_count == 1

    async def test_disabled_skips_rule(self, admin_recipient, openai_counters):
        with patch.object(settings, "OPENAI_ALERT_ENABLED", False):
            monitor = make_monitor([ok(exposition())] * 2, admin_recipient)
            await monitor.check_once()
            openai_counters.metrics.failed_requests = 99
            await monitor.check_once()
        admin_recipient.send_notification.assert_not_called()

    async def test_error_text_redacted_and_truncated(
        self, admin_recipient, openai_counters
    ):
        openai_counters.recent_requests.append(
            {
                "success": False,
                "error": "401 invalid key sk-supersecretvalue123 " + "x" * 300,
            }
        )
        monitor = make_monitor([ok(exposition())] * 2, admin_recipient)
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()
        message = admin_recipient.send_notification.call_args[0][1]
        assert "sk-supersecretvalue123" not in message
        assert "sk-***" in message
        assert "x" * 201 not in message

    async def test_counters_unavailable_bridge_rules_still_work(self, admin_recipient):
        with patch("app.core.openai_monitoring.openai_monitor", object()):
            monitor = make_monitor(
                [
                    ok(exposition(undecryptable=0)),
                    ok(exposition(undecryptable=10)),
                ],
                admin_recipient,
            )
            await monitor.check_once()
            await monitor.check_once()
        assert admin_recipient.send_notification.call_count == 1
        assert (
            "недешифруемые" in admin_recipient.send_notification.call_args[0][1].lower()
        )


class TestOpenAIDuringBridgeOutage:
    """The OpenAI rule runs on every poll, even when the bridge is down."""

    async def _assert_openai_alerted(self, admin_recipient):
        assert admin_recipient.send_notification.call_count == 1
        assert "OpenAI" in admin_recipient.send_notification.call_args[0][1]

    async def test_alert_fires_when_client_raises(
        self, admin_recipient, openai_counters
    ):
        monitor = make_monitor(
            [RuntimeError("boom"), RuntimeError("boom")], admin_recipient
        )
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()
        await self._assert_openai_alerted(admin_recipient)

    async def test_alert_fires_when_result_not_ok(
        self, admin_recipient, openai_counters
    ):
        monitor = make_monitor([fail(), fail()], admin_recipient)
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()
        await self._assert_openai_alerted(admin_recipient)

    async def test_alert_fires_when_metrics_unparseable(
        self, admin_recipient, openai_counters
    ):
        monitor = make_monitor(
            [ok("totally {{{ not prometheus"), ok("totally {{{ not prometheus")],
            admin_recipient,
        )
        await monitor.check_once()
        openai_counters.metrics.failed_requests = 5
        await monitor.check_once()
        await self._assert_openai_alerted(admin_recipient)
