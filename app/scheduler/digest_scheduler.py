import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.data_cleanup import cleanup_service
from app.core.digest_delivery import DigestSendResult
from app.core.repository_factory import repository_factory
from app.core.user_utils import get_user_settings
from app.database.connection import get_db_session
from app.models.database import MonitoredChat, User, WhatsAppMessage
from app.models.schemas import WhatsAppMessageWebhook
from app.openai_service.service import DigestCreationError, OpenAIService
from app.telegram.service import TelegramService
from app.whatsapp.official_service import WhatsAppOfficialService
from app.whatsapp.service import WhatsAppService
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)

# Matches the UserSettings.min_importance_level column default.
DEFAULT_MIN_IMPORTANCE_LEVEL = 3

# Bounded retry of messages whose AI analysis never landed: each 5-minute
# cycle re-queues at most this many rows, and a row is abandoned once its
# processing_attempts counter (bumped by analyze_and_save_message on failure)
# reaches the cap.
UNANALYZED_RETRY_BATCH_SIZE = 20
UNANALYZED_RETRY_MAX_ATTEMPTS = 3


@dataclass
class _DigestRecipient:
    """Detached snapshot of the User fields the digest pipeline needs.

    The per-user work happens after the listing session is closed, so ORM
    objects cannot be passed around: touching a lazy relationship on a
    detached User would raise. digest_preference is a SimpleNamespace with a
    .name attribute so `user.digest_preference.name` resolves the same way
    for snapshots and ORM users.
    """

    id: int
    username: str
    telegram_channel_id: str | None
    digest_preference: SimpleNamespace | None


class DigestScheduler:
    """Schedules and sends periodic digests to users."""

    def __init__(
        self,
        openai_service: OpenAIService | None = None,
        telegram_service: TelegramService | None = None,
        whatsapp_service: WhatsAppService | None = None,
        whatsapp_official_service: WhatsAppOfficialService | None = None,
    ):
        from app.dependencies import (
            get_openai_service,
            get_telegram_service,
            get_whatsapp_official_service,
            get_whatsapp_service,
        )

        self.openai_service = openai_service or get_openai_service()
        self.telegram_service = telegram_service or get_telegram_service()
        self.whatsapp_service = whatsapp_service or get_whatsapp_service()
        self.whatsapp_official_service = (
            whatsapp_official_service or get_whatsapp_official_service()
        )
        self.is_running = False
        self.last_digest_run: datetime | None = None
        self.last_cleanup_run: datetime | None = None
        self.last_error: str | None = None
        self.last_error_time: datetime | None = None

    async def start_scheduler(self):
        """Start task scheduler"""
        self.is_running = True
        logger.info("Digest scheduler started")

        # Start a separate task for daily cleanup
        asyncio.create_task(self.daily_cleanup_scheduler())

        while self.is_running:
            try:
                await self.process_all_users()
                await asyncio.sleep(300)  # Check every 5 minutes
            except Exception as e:
                logger.error(f"Error in scheduler loop: {e}")
                await asyncio.sleep(60)  # Wait a minute on error

    async def daily_cleanup_scheduler(self):
        """Daily data cleanup at 3:00 AM"""
        while self.is_running:
            try:
                now = datetime.now(UTC)
                # Calculate time until next run (3:00 AM)
                next_run = now.replace(hour=3, minute=0, second=0, microsecond=0)
                if next_run <= now:
                    next_run += timedelta(days=1)

                wait_seconds = (next_run - now).total_seconds()
                logger.info(
                    f"Next daily cleanup scheduled for {next_run.strftime('%Y-%m-%d %H:%M:%S')} (in {wait_seconds / 3600:.1f} hours)"
                )

                await asyncio.sleep(wait_seconds)

                if self.is_running:
                    await self.run_daily_cleanup()

            except Exception as e:
                logger.error(f"Error in daily cleanup scheduler: {e}")
                await asyncio.sleep(3600)  # Wait an hour on error

    async def run_daily_cleanup(self):
        """Run daily cleanup with notifications"""
        try:
            logger.info("Starting daily data cleanup...")

            # Start cleanup
            cleanup_results = await cleanup_service.run_full_cleanup()

            if "error" not in cleanup_results:
                messages_deleted = cleanup_results.get("messages", {}).get(
                    "messages_deleted", 0
                )
                digests_deleted = cleanup_results.get("digests", {}).get(
                    "digests_deleted", 0
                )
                logs_deleted = cleanup_results.get("system_logs", {}).get(
                    "logs_deleted", 0
                )
                users_processed = cleanup_results.get("messages", {}).get(
                    "users_processed", 0
                )

                # Send notification to administrator
                await self.send_cleanup_notification(
                    messages_deleted, digests_deleted, logs_deleted, users_processed
                )

                logger.info(
                    f"Daily cleanup completed: {messages_deleted} messages, "
                    f"{digests_deleted} digests, {logs_deleted} logs deleted, "
                    f"{users_processed} users processed"
                )
            else:
                logger.error(f"Daily cleanup failed: {cleanup_results['error']}")
                await self.send_cleanup_error_notification(cleanup_results["error"])

        except Exception as e:
            logger.error(f"Error in daily cleanup: {e}")
            await self.send_cleanup_error_notification(str(e))
        finally:
            # Update last cleanup run time
            self.last_cleanup_run = datetime.now(UTC)

    async def send_cleanup_notification(
        self,
        messages_deleted: int,
        digests_deleted: int,
        logs_deleted: int,
        users_processed: int,
    ):
        """Send cleanup results to the administrator.

        Housekeeping stats are operator information, so they go only to
        ADMIN_USER_ID - the same recipient as the cleanup error notification.
        """
        try:
            message = f"""🧹 **Ежедневная очистка данных завершена**

📊 **Результаты:**
• Сообщений удалено: {messages_deleted}
• Дайджестов удалено: {digests_deleted}
• Системных логов удалено: {logs_deleted}
• Пользователей обработано: {users_processed}

⏰ Время: {datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")} UTC"""

            with get_db_session() as db:
                admin_user = repository_factory.get_user_repository().get_by_id(
                    db, settings.ADMIN_USER_ID
                )
                if admin_user and admin_user.telegram_channel_id:
                    await self.telegram_service.send_notification(
                        admin_user.telegram_channel_id, message
                    )

        except Exception as e:
            logger.error(f"Error sending cleanup notification: {e}")

    async def send_cleanup_error_notification(self, error_message: str):
        """Send notification about cleanup error"""
        try:
            message = f"""❌ **Ошибка ежедневной очистки данных**

🔍 **Детали ошибки:**
{error_message}

⏰ Время: {datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")} UTC

⚠️ Рекомендуется проверить логи системы."""

            with get_db_session() as db:
                admin_user = repository_factory.get_user_repository().get_by_id(
                    db, settings.ADMIN_USER_ID
                )
                if admin_user and admin_user.telegram_channel_id:
                    await self.telegram_service.send_notification(
                        admin_user.telegram_channel_id, message
                    )

        except Exception as e:
            logger.error(f"Error sending cleanup error notification: {e}")

    async def process_all_users(self):
        """Processing all users"""
        try:
            await self._retry_unanalyzed_messages()

            with get_db_session() as db:
                users = repository_factory.get_user_repository().get_active_users_with_preferences(
                    db
                )

                recipients = []
                for user in users:
                    try:
                        if await self.should_create_digest(user, db):
                            recipients.append(
                                _DigestRecipient(
                                    id=user.id,
                                    username=user.username,
                                    telegram_channel_id=user.telegram_channel_id,
                                    digest_preference=(
                                        SimpleNamespace(
                                            name=user.digest_preference.name
                                        )
                                        if user.digest_preference
                                        else None
                                    ),
                                )
                            )
                    except Exception as e:
                        db.rollback()
                        self.last_error = str(e)
                        self.last_error_time = datetime.now(UTC)
                        logger.error(f"Error checking user {user.username}: {e}")

            # The listing session is closed before any AI or delivery work:
            # each digest opens its own short-lived sessions so a slow OpenAI
            # response (including the rate-limit sleep) never pins a pool
            # connection "idle in transaction" for the whole fan-out.
            for recipient in recipients:
                try:
                    await self.create_and_send_digest(recipient)
                except Exception as e:
                    self.last_error = str(e)
                    self.last_error_time = datetime.now(UTC)
                    logger.error(f"Error processing user {recipient.username}: {e}")

            self.last_digest_run = datetime.now(UTC)

        except Exception as e:
            self.last_error = str(e)
            self.last_error_time = datetime.now(UTC)
            logger.error(f"Error in process_all_users: {e}", exc_info=True)

    async def _retry_unanalyzed_messages(self):
        """Best-effort re-queue of messages whose AI analysis never landed.

        analyze_and_save_message swallows its errors, so a transient OpenAI
        outage leaves rows stuck at ai_analyzed=False forever and they never
        reach a digest. Each 5-minute cycle re-queues a bounded batch;
        processing_attempts (incremented by analyze_and_save_message on
        failure) gives up on permanently failing rows. Never raises.
        """
        from app.api.whatsapp_webhooks import (
            EMPTY_CONTENT_PLACEHOLDER,
            analyze_and_save_message,
        )

        try:
            pending: list[tuple[WhatsAppMessageWebhook, int, str]] = []
            with get_db_session() as db:
                rows = (
                    db.query(WhatsAppMessage)
                    .join(
                        MonitoredChat,
                        WhatsAppMessage.chat_id == MonitoredChat.id,
                    )
                    .filter(
                        or_(
                            WhatsAppMessage.ai_analyzed.is_(False),
                            WhatsAppMessage.ai_analyzed.is_(None),
                        ),
                        or_(
                            WhatsAppMessage.processing_attempts
                            < UNANALYZED_RETRY_MAX_ATTEMPTS,
                            WhatsAppMessage.processing_attempts.is_(None),
                        ),
                        # Media without a caption carries no text to analyse;
                        # analyze_and_save_message closes those rows out.
                        WhatsAppMessage.content != EMPTY_CONTENT_PLACEHOLDER,
                    )
                    .limit(UNANALYZED_RETRY_BATCH_SIZE)
                    .all()
                )
                for message in rows:
                    chat = message.chat
                    # Nothing to analyse: analyze_and_save_message returns early
                    # without touching the row, so retrying it would spin forever.
                    if not (message.content or "").strip():
                        continue
                    pending.append(
                        (
                            WhatsAppMessageWebhook(
                                userId=str(chat.user_id),
                                messageId=message.message_id,
                                chatId=chat.chat_id,
                                chatName=chat.chat_name,
                                chatType=chat.chat_type or "unknown",
                                sender=message.sender or None,
                                content=message.content,
                                timestamp=(
                                    message.timestamp.isoformat()
                                    if message.timestamp
                                    else datetime.now(UTC).isoformat()
                                ),
                                # The webhook schema bounds importance to 1..5;
                                # a legacy row outside that range must not fail
                                # the whole batch with a ValidationError.
                                importance=max(
                                    1, min(5, int(message.importance_score or 1))
                                ),
                                hasMedia=bool(message.has_media),
                            ),
                            message.chat_id,
                            str(chat.user_id),
                        )
                    )

            if not pending:
                return

            logger.info(f"Retrying AI analysis for {len(pending)} unanalyzed messages")
            for webhook, chat_db_id, user_id in pending:
                try:
                    # Replayed backlog must not fire urgent alerts for weeks-old
                    # messages; the digest is where they surface.
                    await analyze_and_save_message(
                        webhook, chat_db_id, user_id, notify_urgent=False
                    )
                except Exception as e:
                    logger.warning(
                        f"Retry analysis failed for message {webhook.messageId}: {e}"
                    )
        except Exception as e:
            logger.error(f"Error in unanalyzed-message retry driver: {e}")

    async def should_create_digest(self, user: User, db: Session) -> bool:
        """Check whether a digest should be created for the user"""
        interval = user.digest_interval_hours or 4
        return repository_factory.get_digest_log_repository().should_create_digest(
            db, user.id, interval
        )

    def _get_min_importance_level(self, user: User, db: Session) -> int:
        """Digest importance threshold configured by the user."""
        try:
            user_settings = get_user_settings(user.id, db)
            return int(user_settings.min_importance_level)
        except Exception as e:
            logger.warning(
                f"Could not read min_importance_level for user {user.username}: {e}. "
                f"Using default {DEFAULT_MIN_IMPORTANCE_LEVEL}."
            )
            return DEFAULT_MIN_IMPORTANCE_LEVEL

    async def create_and_send_digest(
        self, user: "User | _DigestRecipient", db: Session | None = None
    ) -> DigestSendResult:
        """Create and send a digest for the user.

        `db` is accepted for backward compatibility with the admin trigger
        route but is intentionally unused: each phase opens its own
        short-lived session so no pool connection is held across the OpenAI
        call or the delivery fan-out.

        Returns a DigestSendResult so callers never assume delivery succeeded
        when the method returned without raising.
        """
        try:
            logger.info(f"Creating digest for user {user.username}")

            with get_db_session() as db:
                monitored_chats = repository_factory.get_monitored_chat_repository().get_active_chats_for_user(
                    db, user.id
                )

                if not monitored_chats:
                    logger.info(f"No monitored chats for user {user.username}")
                    return DigestSendResult.skipped("Нет отслеживаемых чатов")

                min_importance_level = self._get_min_importance_level(user, db)

                chat_messages: dict[str, list[dict[str, Any]]] = {}
                total_important_messages = 0
                processed_message_ids = []

                for chat in monitored_chats:
                    messages = repository_factory.get_whatsapp_message_repository().get_important_messages_for_digest(
                        db, chat.id, min_importance_level
                    )

                    if messages:
                        display_name = (
                            chat.custom_name if chat.custom_name else chat.chat_name
                        )
                        chat_messages[display_name] = []
                        for msg in messages:
                            msg_data = {
                                "chat_name": display_name,
                                "sender": msg.sender,
                                "content": msg.content,
                                "importance": msg.importance_score,
                                "timestamp": msg.timestamp,
                            }
                            chat_messages[display_name].append(msg_data)
                            total_important_messages += 1
                            processed_message_ids.append(msg.id)

            if not chat_messages:
                logger.info(f"No important messages for user {user.username}")
                return DigestSendResult.skipped("Нет важных сообщений для дайджеста")

            try:
                digest_content = await self.openai_service.create_digest_by_chats(
                    chat_messages
                )
            except DigestCreationError as e:
                logger.error(
                    f"AI service failed to create digest for user {user.username}: {e}. "
                    f"{total_important_messages} messages preserved for next cycle."
                )
                await self._notify_admin_digest_failure(
                    user, e, total_important_messages
                )
                return DigestSendResult.failed(f"Ошибка AI при создании дайджеста: {e}")

            telegram_sent = False
            whatsapp_sent = False
            telegram_error = None
            whatsapp_error = None

            if user.digest_preference:
                preference_name = user.digest_preference.name

                if preference_name == "telegram":
                    if not user.telegram_channel_id:
                        telegram_error = "No Telegram channel ID configured"
                        logger.warning(
                            f"No telegram_channel_id for user {user.username}"
                        )
                    else:
                        try:
                            telegram_sent = await self.telegram_service.send_digest(
                                str(user.telegram_channel_id), digest_content
                            )
                        except Exception as e:
                            telegram_error = str(e)
                            logger.error(
                                f"Failed to send Telegram digest to user {user.username}: {e}"
                            )

                elif preference_name == "whatsapp":
                    try:
                        with get_db_session() as db:
                            phone_numbers = repository_factory.get_whatsapp_phone_repository().get_phone_numbers_for_user(
                                db, user.id
                            )
                        if phone_numbers:
                            result = await self.whatsapp_official_service.send_digest_to_multiple_phones(
                                phone_numbers, digest_content, user.username
                            )
                            success_count = result["success_count"]
                            error_count = result["error_count"]
                            # Partial delivery must not count as sent: marking
                            # the messages processed here would silently drop
                            # them for the phones that never received them.
                            # The failure branch below still writes a
                            # digest_log row, so the phones that did fail get
                            # another attempt after the user's digest interval
                            # rather than every 5 minutes.
                            whatsapp_sent = error_count == 0 and success_count == len(
                                phone_numbers
                            )
                            if not whatsapp_sent:
                                whatsapp_error = (
                                    f"Delivered to {success_count}/{len(phone_numbers)} "
                                    f"phone numbers"
                                )
                                logger.error(
                                    f"Partial WhatsApp digest delivery for user "
                                    f"{user.username}: {whatsapp_error}"
                                )
                        else:
                            whatsapp_error = "No WhatsApp phone numbers configured"
                            logger.warning(
                                f"No WhatsApp phone numbers for user {user.username}"
                            )
                    except Exception as e:
                        whatsapp_error = str(e)
                        logger.error(
                            f"Failed to send WhatsApp digest to user {user.username}: {e}"
                        )
            else:
                if not user.telegram_channel_id:
                    telegram_error = "No Telegram channel ID configured"
                    logger.warning(
                        f"No telegram_channel_id for user {user.username}, "
                        f"cannot send fallback Telegram digest"
                    )
                else:
                    try:
                        telegram_sent = await self.telegram_service.send_digest(
                            str(user.telegram_channel_id), digest_content
                        )
                    except Exception as e:
                        telegram_error = str(e)
                        logger.error(
                            f"Failed to send fallback Telegram digest to user {user.username}: {e}"
                        )

            digest_log_data = {
                "user_id": user.id,
                "digest_content": digest_content,
                "message_count": total_important_messages,
                "telegram_sent": telegram_sent,
                "telegram_error": telegram_error,
                "whatsapp_sent": whatsapp_sent,
                "whatsapp_error": whatsapp_error,
            }

            with get_db_session() as db:
                if telegram_sent or whatsapp_sent:
                    repository_factory.get_whatsapp_message_repository().mark_as_processed(
                        db, processed_message_ids
                    )
                repository_factory.get_digest_log_repository().create(
                    db, digest_log_data
                )

            if telegram_sent or whatsapp_sent:
                logger.info(
                    f"Digest created and sent for user {user.username}. "
                    f"Messages: {total_important_messages}, Chats: {len(chat_messages)}"
                )
                return DigestSendResult.sent(
                    telegram_sent=telegram_sent,
                    whatsapp_sent=whatsapp_sent,
                    reason="Дайджест успешно создан и отправлен",
                )

            logger.error(
                f"Digest delivery failed for user {user.username}. "
                f"Telegram error: {telegram_error}, WhatsApp error: {whatsapp_error}. "
                f"{total_important_messages} messages preserved for the next cycle."
            )
            # The messages stay unprocessed so the next successful digest
            # still carries them, but the failed attempt is logged anyway:
            # should_create_digest() keys off the last digest_log row, so
            # without it every 5-minute tick would regenerate and re-attempt
            # delivery. With it, the retry (including the phone numbers that
            # failed in a partial WhatsApp delivery) waits a full interval
            # instead of spamming both the AI and the recipients.
            await self._notify_admin_delivery_failure(
                user,
                telegram_error,
                whatsapp_error,
                total_important_messages,
            )
            failure_parts = [p for p in (telegram_error, whatsapp_error) if p]
            return DigestSendResult.failed(
                "; ".join(failure_parts)
                if failure_parts
                else "Доставка дайджеста не удалась"
            )

        except Exception as e:
            logger.error(f"Error creating digest for user {user.username}: {e}")
            raise

    async def _notify_admin_digest_failure(
        self,
        user: User,
        error: DigestCreationError,
        message_count: int,
    ):
        """Notify admin via Telegram when digest creation fails due to AI issues."""
        try:
            service_status = self.openai_service.get_service_status()
            cb_state = service_status.get("circuit_breaker_state", "unknown")
            failure_count = service_status.get("failure_count", "unknown")

            cause_detail = str(error.cause) if error.cause else "N/A"

            message = (
                f"⚠️ **Ошибка создания дайджеста**\n\n"
                f"👤 Пользователь: {user.username}\n"
                f"📩 Сообщений ожидает: {message_count}\n"
                f"❌ Ошибка: {error}\n"
                f"🔍 Причина: {cause_detail}\n\n"
                f"🔌 Circuit Breaker: {cb_state}\n"
                f"💥 Неудачных вызовов: {failure_count}\n\n"
                f"⏰ {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')} UTC\n\n"
                f"💡 Проверьте: API-ключ OpenAI, лимиты биллинга, "
                f"доступность API."
            )

            with get_db_session() as db:
                admin_user = repository_factory.get_user_repository().get_by_id(
                    db, settings.ADMIN_USER_ID
                )
                if admin_user and admin_user.telegram_channel_id:
                    await self.telegram_service.send_notification(
                        admin_user.telegram_channel_id, message
                    )
        except Exception as notify_err:
            logger.error(
                f"Failed to send admin notification about digest failure: {notify_err}"
            )

    async def _notify_admin_delivery_failure(
        self,
        user: User,
        telegram_error: str | None,
        whatsapp_error: str | None,
        message_count: int,
    ):
        """Notify admin when a generated digest could not be delivered.

        Covers both a total failure and a partial WhatsApp fan-out, since the
        latter is treated as undelivered: the messages are kept for the retry.
        """
        try:
            message = (
                f"⚠️ **Дайджест не доставлен**\n\n"
                f"👤 Пользователь: {user.username}\n"
                f"📩 Сообщений ожидает: {message_count}\n"
                f"✈️ Telegram: {telegram_error or 'не использовался'}\n"
                f"📱 WhatsApp: {whatsapp_error or 'не использовался'}\n\n"
                f"⏰ {datetime.now(UTC).strftime('%Y-%m-%d %H:%M:%S')} UTC\n\n"
                f"💡 Сообщения сохранены и войдут в следующий дайджест."
            )

            with get_db_session() as db:
                admin_user = repository_factory.get_user_repository().get_by_id(
                    db, settings.ADMIN_USER_ID
                )
                if admin_user and admin_user.telegram_channel_id:
                    await self.telegram_service.send_notification(
                        admin_user.telegram_channel_id, message
                    )
        except Exception as notify_err:
            logger.error(
                f"Failed to send admin notification about delivery failure: "
                f"{notify_err}"
            )

    def stop_scheduler(self):
        """Stop the scheduler"""
        self.is_running = False
        logger.info("Digest scheduler stopped")

    def get_next_run_time(self):
        """Get information about next scheduled runs"""
        if not self.is_running:
            return {
                "digest_processing": None,
                "daily_cleanup": None,
                "status": "stopped",
            }

        now = datetime.now(UTC)

        # Calculate next digest processing (every 5 minutes from last run)
        if self.last_digest_run:
            next_digest = self.last_digest_run + timedelta(minutes=5)
            if next_digest <= now:
                next_digest = now + timedelta(minutes=5)
        else:
            next_digest = now + timedelta(minutes=5)

        # Calculate next daily cleanup (3:00 AM)
        next_cleanup = now.replace(hour=3, minute=0, second=0, microsecond=0)
        if next_cleanup <= now:
            next_cleanup += timedelta(days=1)

        return {
            "digest_processing": next_digest.isoformat(),
            "daily_cleanup": next_cleanup.isoformat(),
            "status": "running",
            "last_digest_run": (
                self.last_digest_run.isoformat() if self.last_digest_run else None
            ),
            "last_cleanup_run": (
                self.last_cleanup_run.isoformat() if self.last_cleanup_run else None
            ),
            "last_error": self.last_error,
            "last_error_time": (
                self.last_error_time.isoformat() if self.last_error_time else None
            ),
        }

    async def run_data_cleanup(self):
        """Start data cleanup"""
        try:
            logger.info("Starting scheduled data cleanup...")
            cleanup_results = await cleanup_service.run_full_cleanup()

            if "error" not in cleanup_results:
                messages_deleted = cleanup_results.get("messages", {}).get(
                    "messages_deleted", 0
                )
                digests_deleted = cleanup_results.get("digests", {}).get(
                    "digests_deleted", 0
                )
                logs_deleted = cleanup_results.get("system_logs", {}).get(
                    "logs_deleted", 0
                )

                logger.info(
                    f"Data cleanup completed: {messages_deleted} messages, "
                    f"{digests_deleted} digests, {logs_deleted} logs deleted"
                )
            else:
                logger.error(f"Data cleanup failed: {cleanup_results['error']}")

        except Exception as e:
            logger.error(f"Error in data cleanup: {e}")
