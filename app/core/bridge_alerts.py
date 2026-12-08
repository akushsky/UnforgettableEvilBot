"""API-side monitor for the bridge's Prometheus metrics and the OpenAI failure counter.

The bridge counts undecryptable inbound drops, outbox backlog and
reconnects on GET /metrics, and the API counts failed OpenAI requests
in-process, but nothing surfaced either signal. This monitor polls the
endpoint, diffs the OpenAI counter, and notifies the admin on Telegram
(ADMIN_USER_ID, same recipient mechanism as the digest scheduler) when
the numbers show trouble, with a per-key cooldown and one "resolved"
notification when a persistent condition clears.

Undecryptable drops are summed over a sliding window rather than per
poll: a single drop is normal noise while sender keys are redistributed
after a re-pair, and alerting on every one of them drowns the admin.

State is in-memory only: the counters are process-lifetime too, so a
restart on either side simply re-baselines.
"""

import asyncio
import re
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime

from prometheus_client.parser import text_string_to_metric_families

from app.core.repository_factory import repository_factory
from app.database.connection import get_db_session
from app.telegram.service import TelegramService
from app.whatsapp.service import WhatsAppService
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

METRIC_MESSAGES_SKIPPED = "bridge_messages_skipped_total"
METRIC_OUTBOX_PENDING = "bridge_outbox_pending"
METRIC_RECONNECTS = "bridge_reconnects_total"
REASON_UNDECRYPTABLE = "undecryptable"

# (sample name, frozenset of (label, value) pairs) -> float
MetricKey = tuple[str, frozenset]


def parse_metrics(text: str) -> dict[MetricKey, float]:
    """Parse Prometheus exposition into {sample key: value}."""
    result: dict[MetricKey, float] = {}
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            result[(sample.name, frozenset(sample.labels.items()))] = float(
                sample.value
            )
    return result


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


class BridgeAlertMonitor:
    """Polls the bridge's GET /metrics and alerts the admin on trouble.

    check_once() and run() never raise: every failure is logged and the
    polling loop keeps going.
    """

    def __init__(
        self,
        whatsapp_service: WhatsAppService | None = None,
        telegram_service: TelegramService | None = None,
        interval_seconds: int | None = None,
        cooldown_seconds: int | None = None,
        clock: Callable[[], float] | None = None,
    ):
        from app.dependencies import get_telegram_service, get_whatsapp_service

        self.whatsapp_service = whatsapp_service or get_whatsapp_service()
        self.telegram_service = telegram_service or get_telegram_service()
        self.interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else settings.BRIDGE_ALERTS_INTERVAL_SECONDS
        )
        self.cooldown_seconds = (
            cooldown_seconds
            if cooldown_seconds is not None
            else settings.BRIDGE_ALERT_COOLDOWN_SECONDS
        )
        self.is_running = False
        # Every timestamp in the monitor comes from this clock, so tests can
        # move time without touching the event loop's own clock.
        self.clock = clock or time.monotonic

        # (kind, user_id) -> last seen counter value. A series that has
        # never been seen (first poll, new user) is baselined silently; a
        # value below the baseline means the bridge restarted.
        self._counter_baselines: dict[tuple[str, str], float] = {}
        # user_id -> [(timestamp, rise)] of undecryptable drops inside the
        # sliding window, oldest first.
        self._undecryptable_window: dict[str, deque[tuple[float, float]]] = {}
        # user_id -> consecutive polls with outbox pending >= threshold
        self._outbox_strikes: dict[str, int] = {}
        # user_ids whose outbox gauge was present on the previous poll
        self._outbox_known: set[str] = set()
        self._unreachable_strikes = 0
        # OpenAI failed_requests counter at the previous poll. A series
        # that has never been seen is baselined silently; a value below
        # the baseline means the API restarted.
        self._openai_failed_baseline: int | None = None
        # successful_requests value recorded when the failure alert
        # fired; growth past it means OpenAI recovered.
        self._openai_success_at_alert: int | None = None
        # alert keys currently firing -> last notification time (monotonic)
        self._active: set[str] = set()
        self._last_notified: dict[str, float] = {}

    async def run(self) -> None:
        """Poll the bridge every interval until stopped or cancelled."""
        self.is_running = True
        logger.info(f"Bridge alert monitor started (interval {self.interval_seconds}s)")
        while self.is_running:
            try:
                await self.check_once()
            except Exception as e:
                logger.error(f"Bridge alert check failed: {e}")
            await asyncio.sleep(self.interval_seconds)
        logger.info("Bridge alert monitor stopped")

    def stop(self) -> None:
        """Stop the polling loop."""
        self.is_running = False

    async def check_once(self) -> None:
        """Poll once and evaluate every alert rule.

        The bridge rules and the OpenAI rule are independent signals: a
        bridge outage must not silence the OpenAI check, and a broken
        OpenAI counter must not break the bridge rules.
        """
        try:
            await self._check_bridge()
        except Exception as e:
            logger.error(f"Bridge alert check failed: {e}")
        try:
            await self._check_openai()
        except Exception as e:
            logger.error(f"OpenAI alert check failed: {e}")

    async def _check_bridge(self) -> None:
        """Poll the bridge's GET /metrics and evaluate the bridge rules."""
        try:
            result = await self.whatsapp_service.get_metrics_text()
        except Exception as e:
            await self._handle_unreachable(str(e))
            return
        if not result.get("ok"):
            await self._handle_unreachable(str(result.get("error") or "unknown error"))
            return
        try:
            samples = parse_metrics(result.get("text") or "")
        except Exception as e:
            await self._handle_unreachable(f"metrics parse error: {e}")
            return

        if self._unreachable_strikes:
            self._unreachable_strikes = 0
            await self._resolve(
                "unreachable",
                "✅ **Мост WhatsApp снова доступен**\n\n"
                "📡 GET /metrics отвечает\n"
                f"⏰ {_timestamp()} UTC",
            )

        await self._check_counters(samples)
        await self._check_outbox(samples)

    async def _check_counters(self, samples: dict[MetricKey, float]) -> None:
        """Rising-counter rules: undecryptable drops and reconnects."""
        for (name, labels), value in samples.items():
            label_map = dict(labels)
            user_id = label_map.get("user_id")
            if user_id is None:
                continue
            if name == METRIC_MESSAGES_SKIPPED:
                if label_map.get("reason") != REASON_UNDECRYPTABLE:
                    continue
                kind = "undecryptable"
            elif name == METRIC_RECONNECTS:
                kind = "reconnects"
            else:
                continue

            key = (kind, user_id)
            baseline = self._counter_baselines.get(key)
            if baseline is None or value < baseline:
                # First sighting or bridge restart: baseline, never alert.
                self._counter_baselines[key] = value
                continue

            delta = value - baseline
            self._counter_baselines[key] = value
            if kind == "undecryptable":
                await self._check_undecryptable(user_id, delta, value)
            elif delta >= settings.BRIDGE_ALERT_RECONNECT_DELTA:
                await self._alert(
                    f"{kind}:{user_id}",
                    self._reconnects_message(user_id, delta, value),
                )

    async def _check_undecryptable(
        self, user_id: str, delta: float, value: float
    ) -> None:
        """Undecryptable drops: threshold inside a sliding window -> alert.

        A single drop per poll is normal noise (sender keys are still being
        redistributed after a re-pair), so rises are summed over the last
        window instead of compared per poll. An empty window is what
        resolves the alert.
        """
        now = self.clock()
        window = self._undecryptable_window.setdefault(user_id, deque())
        if delta > 0:
            window.append((now, delta))
        cutoff = now - settings.BRIDGE_ALERT_UNDECRYPTABLE_WINDOW_SECONDS
        while window and window[0][0] <= cutoff:
            window.popleft()
        in_window = sum(rise for _, rise in window)

        key = f"undecryptable:{user_id}"
        if in_window >= settings.BRIDGE_ALERT_UNDECRYPTABLE_DELTA:
            await self._alert(
                key, self._undecryptable_message(user_id, in_window, value)
            )
        else:
            await self._resolve(key, self._undecryptable_resolved_message(user_id))

    @staticmethod
    def _undecryptable_message(user_id: str, in_window: float, value: float) -> str:
        minutes = max(1, settings.BRIDGE_ALERT_UNDECRYPTABLE_WINDOW_SECONDS // 60)
        return (
            f"🚨 **Мост WhatsApp: недешифруемые сообщения**\n\n"
            f"👤 Пользователь: {user_id}\n"
            f"🔐 Пропущено сообщений: +{int(in_window)} за {minutes} мин "
            f"(всего {int(value)}, порог {settings.BRIDGE_ALERT_UNDECRYPTABLE_DELTA})\n"
            f"⏰ {_timestamp()} UTC\n\n"
            f"💡 Signal-сессия не смогла расшифровать входящие "
            f"сообщения — проверьте логи моста."
        )

    @staticmethod
    def _undecryptable_resolved_message(user_id: str) -> str:
        minutes = max(1, settings.BRIDGE_ALERT_UNDECRYPTABLE_WINDOW_SECONDS // 60)
        return (
            f"✅ **Мост WhatsApp: недешифруемые сообщения прекратились**\n\n"
            f"👤 Пользователь: {user_id}\n"
            f"🔐 За {minutes} мин новых нерасшифрованных сообщений нет\n"
            f"⏰ {_timestamp()} UTC"
        )

    @staticmethod
    def _reconnects_message(user_id: str, delta: float, value: float) -> str:
        return (
            f"⚠️ **Мост WhatsApp: частые переподключения**\n\n"
            f"👤 Пользователь: {user_id}\n"
            f"🔁 Переподключений: +{int(delta)} (всего {int(value)}, "
            f"порог {settings.BRIDGE_ALERT_RECONNECT_DELTA})\n"
            f"⏰ {_timestamp()} UTC"
        )

    async def _check_outbox(self, samples: dict[MetricKey, float]) -> None:
        """Outbox backlog: >= threshold on 2 consecutive polls -> alert."""
        threshold = settings.BRIDGE_ALERT_OUTBOX_PENDING
        seen: set[str] = set()
        for (name, labels), value in samples.items():
            if name != METRIC_OUTBOX_PENDING:
                continue
            user_id = dict(labels).get("user_id")
            if user_id is None:
                continue
            seen.add(user_id)
            if value >= threshold:
                self._outbox_strikes[user_id] = self._outbox_strikes.get(user_id, 0) + 1
                if self._outbox_strikes[user_id] >= 2:
                    await self._alert(
                        f"outbox:{user_id}",
                        f"⚠️ **Мост WhatsApp: очередь исходящих**\n\n"
                        f"👤 Пользователь: {user_id}\n"
                        f"📤 Сообщений в очереди: {int(value)} "
                        f"(порог {threshold})\n"
                        f"⏰ {_timestamp()} UTC",
                    )
            else:
                self._outbox_strikes[user_id] = 0
                await self._resolve(
                    f"outbox:{user_id}",
                    "✅ **Мост WhatsApp: очередь исходящих нормализовалась**\n\n"
                    f"👤 Пользователь: {user_id}\n"
                    f"⏰ {_timestamp()} UTC",
                )
        # A vanished gauge series means the user's backlog is gone.
        for user_id in self._outbox_known - seen:
            self._outbox_strikes.pop(user_id, None)
            await self._resolve(
                f"outbox:{user_id}",
                "✅ **Мост WhatsApp: очередь исходящих нормализовалась**\n\n"
                f"👤 Пользователь: {user_id}\n"
                f"⏰ {_timestamp()} UTC",
            )
        self._outbox_known = seen

    async def _check_openai(self) -> None:
        """OpenAI rule: a burst of new failed_requests alerts the admin.

        The balance cannot be read through the API, so a rising failure
        counter is the only signal (e.g. the money ran out). The first
        poll baselines silently; a counter lower than the baseline means
        the API restarted and re-baselines without alerting. Resolved
        fires once when the delta is zero and successful_requests has
        grown since the alert was raised.
        """
        if not settings.OPENAI_ALERT_ENABLED:
            return
        from app.core.openai_monitoring import openai_monitor

        metrics = openai_monitor.metrics
        failed = metrics.failed_requests
        succeeded = metrics.successful_requests

        baseline = self._openai_failed_baseline
        self._openai_failed_baseline = failed
        if baseline is None:
            return
        if failed < baseline:
            self._openai_success_at_alert = succeeded
            return

        delta = failed - baseline
        if delta >= settings.OPENAI_ALERT_FAILURE_DELTA:
            self._openai_success_at_alert = succeeded
            error = self._last_openai_error(
                getattr(openai_monitor, "recent_requests", None) or []
            )
            await self._alert(
                "openai_failures", self._openai_message(delta, failed, error)
            )
        elif (
            delta == 0
            and self._openai_success_at_alert is not None
            and succeeded > self._openai_success_at_alert
        ):
            self._openai_success_at_alert = None
            await self._resolve(
                "openai_failures",
                "✅ **OpenAI снова отвечает**\n\n"
                "📡 Запросы к OpenAI проходят успешно\n"
                f"⏰ {_timestamp()} UTC",
            )

    @staticmethod
    def _last_openai_error(recent_requests: list[dict]) -> str:
        """Error text of the most recent failed request, secrets redacted."""
        for req in reversed(recent_requests):
            if not req.get("success", True):
                error = re.sub(r"sk-[\w-]+", "sk-***", str(req.get("error") or ""))
                return error[:200]
        return ""

    @staticmethod
    def _openai_message(delta: int, failed: int, error: str) -> str:
        message = (
            f"🔥 **OpenAI: массовые ошибки запросов**\n\n"
            f"❌ Ошибок с прошлой проверки: +{delta} (всего {failed})\n"
        )
        if error:
            message += f"💬 Последняя ошибка: {error}\n"
        message += (
            f"⏰ {_timestamp()} UTC\n\n"
            f"💡 Проверьте баланс и лимиты аккаунта OpenAI."
        )
        return message

    async def _handle_unreachable(self, error: str) -> None:
        self._unreachable_strikes += 1
        logger.warning(
            "Bridge /metrics unreachable "
            f"({self._unreachable_strikes} polls in a row): {error}"
        )
        if self._unreachable_strikes >= settings.BRIDGE_ALERT_UNREACHABLE_POLLS:
            await self._alert(
                "unreachable",
                f"🔥 **Мост WhatsApp недоступен**\n\n"
                f"📡 GET /metrics не отвечает "
                f"{self._unreachable_strikes} проверок подряд\n"
                f"❌ Ошибка: {error}\n"
                f"⏰ {_timestamp()} UTC",
            )

    async def _alert(self, key: str, text: str) -> None:
        """Send an alert unless the same key fired inside the cooldown."""
        now = self.clock()
        last = self._last_notified.get(key)
        if (
            key in self._active
            and last is not None
            and now - last < self.cooldown_seconds
        ):
            return
        self._active.add(key)
        self._last_notified[key] = now
        await self._notify_admin(text)

    async def _resolve(self, key: str, text: str) -> None:
        """Send the "resolved" notification exactly once per firing."""
        if key not in self._active:
            return
        self._active.discard(key)
        self._last_notified.pop(key, None)
        await self._notify_admin(text)

    async def _notify_admin(self, text: str) -> None:
        """Telegram the admin, same recipient lookup as the digest scheduler."""
        try:
            with get_db_session() as db:
                admin_user = repository_factory.get_user_repository().get_by_id(
                    db, settings.ADMIN_USER_ID
                )
                if admin_user and admin_user.telegram_channel_id:
                    await self.telegram_service.send_notification(
                        admin_user.telegram_channel_id, text
                    )
        except Exception as e:
            logger.error(f"Failed to send bridge alert to admin: {e}")
