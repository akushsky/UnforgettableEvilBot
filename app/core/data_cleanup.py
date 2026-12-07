from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from app.core.repository_factory import repository_factory
from app.database.connection import get_db_session
from config.logging_config import get_logger
from config.settings import settings

logger = get_logger(__name__)


class DataCleanupService:
    """Service for automatic cleanup of old data"""

    def __init__(self):
        self.logger = get_logger(__name__)

    async def cleanup_old_messages(self, db: Session) -> dict[str, int]:
        """Cleanup of old messages based on user settings"""
        try:
            cleanup_stats = {"messages_deleted": 0, "users_processed": 0, "errors": 0}

            # Get settings for all users
            from app.core.user_utils import get_user_settings

            # Get all users (every row, paged — no silent cap)
            users = repository_factory.get_user_repository().iter_all(db)

            for user in users:
                user_setting = get_user_settings(user.id, db)
                try:
                    # Get maximum message age for the user
                    max_age_hours = int(user_setting.max_message_age_hours)
                    cutoff_time = datetime.now(UTC) - timedelta(hours=max_age_hours)

                    # Find all user chats
                    user_chats = repository_factory.get_monitored_chat_repository().get_active_chats_for_user(
                        db, user_setting.user_id
                    )

                    chat_ids = [chat.id for chat in user_chats]

                    if chat_ids:
                        # Delete old messages
                        deleted_count = repository_factory.get_whatsapp_message_repository().delete_old_messages(
                            db, chat_ids, cutoff_time
                        )

                        cleanup_stats["messages_deleted"] += deleted_count
                        cleanup_stats["users_processed"] += 1

                        self.logger.info(
                            f"Cleaned up {deleted_count} old messages for user {user_setting.user_id} "
                            f"(older than {max_age_hours} hours)"
                        )

                except Exception as e:
                    self.logger.error(
                        f"Error cleaning messages for user {user_setting.user_id}: {e}"
                    )
                    cleanup_stats["errors"] += 1

            db.commit()
            return cleanup_stats

        except Exception as e:
            self.logger.error(f"Error in cleanup_old_messages: {e}")
            db.rollback()
            return {"messages_deleted": 0, "users_processed": 0, "errors": 1}

    async def cleanup_old_digests(
        self, db: Session, days_to_keep: int | None = None
    ) -> dict[str, int]:
        """Cleanup of old digests"""
        # Use settings default if not provided
        days_to_keep = days_to_keep or settings.CLEANUP_OLD_MESSAGES_DAYS

        try:
            cutoff_time = datetime.now(UTC) - timedelta(days=days_to_keep)

            deleted_count = (
                repository_factory.get_digest_log_repository().delete_old_digests(
                    db, cutoff_time
                )
            )

            db.commit()

            self.logger.info(
                f"Cleaned up {deleted_count} old digests (older than {days_to_keep} days)"
            )

            return {"digests_deleted": deleted_count, "days_to_keep": days_to_keep}

        except Exception as e:
            self.logger.error(f"Error in cleanup_old_digests: {e}")
            db.rollback()
            return {"digests_deleted": 0, "errors": 1}

    async def cleanup_old_system_logs(
        self, db: Session, days_to_keep: int | None = None
    ) -> dict[str, int]:
        """Cleanup of old system logs"""
        # Use settings default if not provided
        days_to_keep = days_to_keep or settings.CLEANUP_OLD_SYSTEM_LOGS_DAYS

        try:
            cutoff_time = datetime.now(UTC) - timedelta(days=days_to_keep)

            deleted_count = (
                repository_factory.get_system_log_repository().delete_old_logs(
                    db, cutoff_time
                )
            )

            db.commit()

            self.logger.info(
                f"Cleaned up {deleted_count} old system logs (older than {days_to_keep} days)"
            )

            return {"logs_deleted": deleted_count, "days_to_keep": days_to_keep}

        except Exception as e:
            self.logger.error(f"Error in cleanup_old_system_logs: {e}")
            db.rollback()
            return {"logs_deleted": 0, "errors": 1}

    async def get_storage_stats(self, db: Session) -> dict[str, Any]:
        """Get storage usage statistics"""
        try:
            # Count messages
            total_messages = (
                repository_factory.get_whatsapp_message_repository().get_messages_count(
                    db
                )
            )

            # Count digests
            total_digests = (
                repository_factory.get_digest_log_repository().get_digests_count(db)
            )

            # Count system logs
            total_system_logs = (
                repository_factory.get_system_log_repository().get_logs_count(db)
            )

            # Old messages (older than 7 days)
            week_ago = datetime.now(UTC) - timedelta(days=7)
            old_messages = repository_factory.get_whatsapp_message_repository().get_old_messages_count(
                db, week_ago
            )

            # Old digests (older than 30 days)
            month_ago = datetime.now(UTC) - timedelta(days=30)
            old_digests = (
                repository_factory.get_digest_log_repository().get_old_digests_count(
                    db, month_ago
                )
            )

            return {
                "total_messages": total_messages,
                "total_digests": total_digests,
                "total_system_logs": total_system_logs,
                "old_messages_7_days": old_messages,
                "old_digests_30_days": old_digests,
                "estimated_cleanup_potential": {
                    "messages": old_messages,
                    "digests": old_digests,
                },
            }

        except Exception as e:
            self.logger.error(f"Error getting storage stats: {e}")
            return {"error": str(e)}

    async def preview_cleanup(self, db: Session) -> dict[str, int]:
        """Count what run_full_cleanup would delete — deletes nothing.

        Same rules: messages older than each user's max_message_age_hours in
        that user's active chats, digests older than CLEANUP_OLD_MESSAGES_DAYS,
        system logs older than CLEANUP_OLD_SYSTEM_LOGS_DAYS. retention_hours
        is the smallest max_message_age_hours among users with active chats.
        """
        from app.models.database import WhatsAppMessage

        messages_to_delete = 0
        retention_hours: list[int] = []

        users = repository_factory.get_user_repository().iter_all(db)
        chat_repository = repository_factory.get_monitored_chat_repository()
        settings_repository = repository_factory.get_user_settings_repository()

        for user in users:
            user_chats = chat_repository.get_active_chats_for_user(db, user.id)
            if not user_chats:
                continue

            user_setting = settings_repository.get_by_user_id(db, user.id)
            try:
                max_age_hours = (
                    int(user_setting.max_message_age_hours)
                    if user_setting is not None
                    else 24
                )
            except (TypeError, ValueError):
                max_age_hours = 24

            retention_hours.append(max_age_hours)
            cutoff_time = datetime.now(UTC) - timedelta(hours=max_age_hours)
            chat_ids = [chat.id for chat in user_chats]

            messages_to_delete += (
                db.query(WhatsAppMessage)
                .filter(
                    WhatsAppMessage.chat_id.in_(chat_ids),
                    WhatsAppMessage.timestamp < cutoff_time,
                    WhatsAppMessage.is_processed.is_(True),
                )
                .count()
            )

        digests_cutoff = datetime.now(UTC) - timedelta(
            days=settings.CLEANUP_OLD_MESSAGES_DAYS
        )
        digests_to_delete = (
            repository_factory.get_digest_log_repository().get_old_digests_count(
                db, digests_cutoff
            )
        )

        logs_cutoff = datetime.now(UTC) - timedelta(
            days=settings.CLEANUP_OLD_SYSTEM_LOGS_DAYS
        )
        system_logs_to_delete = (
            repository_factory.get_system_log_repository().get_old_logs_count(
                db, logs_cutoff
            )
        )

        return {
            "messages_to_delete": messages_to_delete,
            "digests_to_delete": digests_to_delete,
            "system_logs_to_delete": system_logs_to_delete,
            "retention_hours": min(retention_hours) if retention_hours else 24,
        }

    async def run_full_cleanup(self) -> dict[str, Any]:
        """Run full cleanup of all data types"""
        try:
            with get_db_session() as db:
                cleanup_results = {
                    "messages": await self.cleanup_old_messages(db),
                    "digests": await self.cleanup_old_digests(db),
                    "system_logs": await self.cleanup_old_system_logs(db),
                    "storage_stats": await self.get_storage_stats(db),
                }

            self.logger.info("Full data cleanup completed successfully")
            return cleanup_results

        except Exception as e:
            self.logger.error(f"Error in full cleanup: {e}")
            return {"error": str(e)}


# Global service instance
cleanup_service = DataCleanupService()
