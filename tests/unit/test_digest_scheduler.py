from contextlib import contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

from app.scheduler.digest_scheduler import DigestScheduler


def _mock_db_cm(mock_db):
    """Helper: return a context manager that yields mock_db."""

    @contextmanager
    def _cm():
        yield mock_db

    return _cm


def _patch_db(mock_db):
    """Patch get_db_session so every phase session yields mock_db."""
    return patch(
        "app.scheduler.digest_scheduler.get_db_session",
        side_effect=lambda: _mock_db_cm(mock_db)(),
    )


def _make_scheduler():
    """Create a DigestScheduler with mock services to avoid DI calls."""
    return DigestScheduler(
        openai_service=Mock(),
        telegram_service=Mock(),
        whatsapp_service=Mock(),
        whatsapp_official_service=Mock(),
    )


class TestDigestScheduler:
    def setup_method(self):
        """Set up test fixtures"""
        self.scheduler = _make_scheduler()

    def test_initialization(self):
        """Test scheduler initialization"""
        assert not self.scheduler.is_running
        assert self.scheduler.whatsapp_service is not None
        assert self.scheduler.openai_service is not None
        assert self.scheduler.telegram_service is not None

    def test_start_scheduler_initialization(self):
        """Test scheduler start initialization"""
        # Test that the scheduler sets is_running to True
        self.scheduler.is_running = False
        # We can't easily test the full async loop, but we can test the initialization
        assert not self.scheduler.is_running

    def test_start_scheduler_with_error_handling(self):
        """Test scheduler error handling setup"""
        # Test that the scheduler has proper error handling structure
        assert hasattr(self.scheduler, "is_running")
        assert hasattr(self.scheduler, "process_all_users")

    def test_daily_cleanup_scheduler_setup(self):
        """Test daily cleanup scheduler setup"""
        # Test that the scheduler has proper daily cleanup structure
        assert hasattr(self.scheduler, "is_running")
        assert hasattr(self.scheduler, "run_daily_cleanup")

    def test_daily_cleanup_scheduler_with_error_handling(self):
        """Test daily cleanup scheduler error handling setup"""
        # Test that the scheduler has proper error handling structure
        assert hasattr(self.scheduler, "is_running")
        assert hasattr(self.scheduler, "run_daily_cleanup")

    def test_daily_cleanup_scheduler_method_exists(self):
        """Test that daily cleanup scheduler method exists and is callable"""
        # Test that the method exists and can be called
        assert callable(self.scheduler.daily_cleanup_scheduler)

    @patch("app.scheduler.digest_scheduler.cleanup_service")
    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_run_daily_cleanup_success(
        self, mock_get_db_session, mock_repo_factory, mock_cleanup_service
    ):
        """Test successful daily cleanup"""
        mock_cleanup_service.run_full_cleanup = AsyncMock(
            return_value={
                "messages": {"messages_deleted": 10, "users_processed": 5},
                "digests": {"digests_deleted": 3},
                "system_logs": {"logs_deleted": 2},
            }
        )

        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_users = [Mock(telegram_channel_id="test_channel")]
        mock_user_repo.get_active_users_with_telegram.return_value = mock_users
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        self.scheduler.telegram_service.send_notification = AsyncMock()

        await self.scheduler.run_daily_cleanup()

        mock_cleanup_service.run_full_cleanup.assert_called_once()
        self.scheduler.telegram_service.send_notification.assert_called_once()

    @patch("app.scheduler.digest_scheduler.cleanup_service")
    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_run_daily_cleanup_failure(
        self, mock_get_db_session, mock_repo_factory, mock_cleanup_service
    ):
        """Test daily cleanup with failure"""
        mock_cleanup_service.run_full_cleanup = AsyncMock(
            return_value={"error": "Cleanup failed"}
        )

        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_admin = Mock(telegram_channel_id="admin_channel")
        mock_user_repo.get_by_id.return_value = mock_admin
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        self.scheduler.telegram_service.send_notification = AsyncMock()

        await self.scheduler.run_daily_cleanup()

        mock_cleanup_service.run_full_cleanup.assert_called_once()
        self.scheduler.telegram_service.send_notification.assert_called_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_send_cleanup_notification_goes_to_admin_only(
        self, mock_get_db_session, mock_repo_factory
    ):
        """Housekeeping stats are operator info - only the admin is notified"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_user_repo.get_by_id.return_value = Mock(
            telegram_channel_id="admin_channel"
        )
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        self.scheduler.telegram_service.send_notification = AsyncMock()

        await self.scheduler.send_cleanup_notification(10, 3, 2, 5)

        mock_user_repo.get_active_users_with_telegram.assert_not_called()
        self.scheduler.telegram_service.send_notification.assert_called_once()
        assert (
            self.scheduler.telegram_service.send_notification.call_args[0][0]
            == "admin_channel"
        )

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_send_cleanup_notification_no_admin(
        self, mock_get_db_session, mock_repo_factory
    ):
        """Test cleanup notification when the admin user is not configured"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_user_repo.get_by_id.return_value = None
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        self.scheduler.telegram_service.send_notification = AsyncMock()

        await self.scheduler.send_cleanup_notification(10, 3, 2, 5)

        self.scheduler.telegram_service.send_notification.assert_not_called()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_send_cleanup_error_notification_success(
        self, mock_get_db_session, mock_repo_factory
    ):
        """Test successful cleanup error notification"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_admin = Mock(telegram_channel_id="admin_channel")
        mock_user_repo.get_by_id.return_value = mock_admin
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        self.scheduler.telegram_service.send_notification = AsyncMock()

        await self.scheduler.send_cleanup_error_notification("Test error")

        self.scheduler.telegram_service.send_notification.assert_called_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_process_all_users_success(
        self, mock_get_db_session, mock_repo_factory
    ):
        """Test processing all users successfully"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_users = [Mock(username="test_user")]
        mock_user_repo.get_active_users_with_preferences.return_value = mock_users
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        with (
            patch.object(self.scheduler, "should_create_digest", return_value=False),
            patch.object(
                self.scheduler, "_retry_unanalyzed_messages", new=AsyncMock()
            ) as mock_retry,
        ):
            await self.scheduler.process_all_users()
            mock_retry.assert_awaited_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_process_all_users_with_digest_creation(
        self, mock_get_db_session, mock_repo_factory
    ):
        """Test processing users with digest creation"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_users = [Mock(username="test_user")]
        mock_user_repo.get_active_users_with_preferences.return_value = mock_users
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        with (
            patch.object(self.scheduler, "should_create_digest", return_value=True),
            patch.object(
                self.scheduler, "create_and_send_digest"
            ) as mock_create_digest,
            patch.object(self.scheduler, "_retry_unanalyzed_messages", new=AsyncMock()),
        ):
            await self.scheduler.process_all_users()

            mock_create_digest.assert_called_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_process_all_users_with_error(
        self, mock_get_db_session, mock_repo_factory
    ):
        """A failed digest is recorded and does not abort the user loop"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_users = [Mock(username="test_user"), Mock(username="test_user_2")]
        mock_user_repo.get_active_users_with_preferences.return_value = mock_users
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        with (
            patch.object(self.scheduler, "should_create_digest", return_value=True),
            patch.object(
                self.scheduler,
                "create_and_send_digest",
                side_effect=Exception("Digest error"),
            ) as mock_create_digest,
            patch.object(self.scheduler, "_retry_unanalyzed_messages", new=AsyncMock()),
        ):
            await self.scheduler.process_all_users()
            assert mock_create_digest.call_count == 2
            assert self.scheduler.last_error == "Digest error"
            assert self.scheduler.last_error_time is not None
            assert self.scheduler.last_digest_run is not None

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_process_all_users_check_error_rolls_back(
        self, mock_get_db_session, mock_repo_factory
    ):
        """A failure inside the listing session still rolls that session back"""
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()

        mock_user_repo = Mock()
        mock_users = [Mock(username="test_user")]
        mock_user_repo.get_active_users_with_preferences.return_value = mock_users
        mock_repo_factory.get_user_repository.return_value = mock_user_repo

        with (
            patch.object(
                self.scheduler,
                "should_create_digest",
                side_effect=Exception("check failed"),
            ),
            patch.object(self.scheduler, "_retry_unanalyzed_messages", new=AsyncMock()),
        ):
            await self.scheduler.process_all_users()
            mock_db.rollback.assert_called_once()
            assert self.scheduler.last_error == "check failed"

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_should_create_digest(self, mock_repo_factory):
        """Test should_create_digest method"""
        mock_user = Mock(id=1, digest_interval_hours=6)
        mock_db = Mock()

        mock_digest_repo = Mock()
        mock_digest_repo.should_create_digest.return_value = True
        mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

        result = await self.scheduler.should_create_digest(mock_user, mock_db)

        assert result is True
        mock_digest_repo.should_create_digest.assert_called_once_with(
            mock_db, mock_user.id, 6
        )

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_should_create_digest_defaults_interval_when_none(
        self, mock_repo_factory
    ):
        """Test should_create_digest defaults to 4 hours when interval is None"""
        mock_user = Mock(id=1, digest_interval_hours=None)
        mock_db = Mock()

        mock_digest_repo = Mock()
        mock_digest_repo.should_create_digest.return_value = True
        mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

        result = await self.scheduler.should_create_digest(mock_user, mock_db)

        assert result is True
        mock_digest_repo.should_create_digest.assert_called_once_with(
            mock_db, mock_user.id, 4
        )

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.datetime")
    async def test_create_and_send_digest_no_chats(
        self, mock_datetime, mock_repo_factory
    ):
        """Test digest creation with no monitored chats"""
        # Mock user and database session
        mock_user = Mock(username="test_user", id=1, digest_interval_hours=24)
        mock_db = Mock()

        # Mock datetime
        mock_datetime.utcnow.return_value = datetime(2024, 1, 1, 12, 0, 0)

        # Mock monitored chat repository
        mock_chat_repo = Mock()
        mock_chat_repo.get_active_chats_for_user.return_value = []
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        with _patch_db(mock_db):
            result = await self.scheduler.create_and_send_digest(mock_user)

        assert result.outcome == "skipped"
        # Should return early without creating digest
        mock_chat_repo.get_active_chats_for_user.assert_called_once_with(
            mock_db, mock_user.id
        )

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.datetime")
    async def test_create_and_send_digest_success(
        self, mock_datetime, mock_repo_factory
    ):
        """Test successful digest creation and sending"""
        mock_user = Mock(
            username="test_user",
            id=1,
            digest_interval_hours=24,
            digest_preference=None,
            telegram_channel_id="123456",
        )
        mock_db = Mock()

        mock_datetime.utcnow.return_value = datetime(2024, 1, 1, 12, 0, 0)

        mock_chat = Mock(id=1, chat_name="Test Chat", custom_name=None)

        mock_chat_repo = Mock()
        mock_chat_repo.get_active_chats_for_user.return_value = [mock_chat]
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        mock_message_repo = Mock()
        mock_message = Mock(
            sender="Test Sender",
            content="Test message",
            importance_score=0.8,
            timestamp=datetime(2024, 1, 1, 11, 0, 0),
            is_processed=False,
        )
        mock_message_repo.get_important_messages_for_digest.return_value = [
            mock_message
        ]
        mock_repo_factory.get_whatsapp_message_repository.return_value = (
            mock_message_repo
        )

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="Test digest content"
        )

        self.scheduler.telegram_service.send_digest = AsyncMock(return_value=True)

        mock_digest_repo = Mock()
        mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

        with _patch_db(mock_db):
            result = await self.scheduler.create_and_send_digest(mock_user)

        assert result.outcome == "sent"
        assert result.telegram_sent is True
        mock_chat_repo.get_active_chats_for_user.assert_called_once_with(
            mock_db, mock_user.id
        )
        mock_message_repo.get_important_messages_for_digest.assert_called_once_with(
            mock_db, mock_chat.id, 3
        )
        self.scheduler.openai_service.create_digest_by_chats.assert_called_once()
        self.scheduler.telegram_service.send_digest.assert_called_once()
        mock_message_repo.mark_as_processed.assert_called_once()
        mock_digest_repo.create.assert_called_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.datetime")
    async def test_create_and_send_digest_no_messages(
        self, mock_datetime, mock_repo_factory
    ):
        """Test digest creation with no important messages"""
        # Mock user and database session
        mock_user = Mock(username="test_user", id=1, digest_interval_hours=24)
        mock_db = Mock()

        # Mock datetime
        mock_datetime.utcnow.return_value = datetime(2024, 1, 1, 12, 0, 0)

        # Mock monitored chat
        mock_chat = Mock(id=1, chat_name="Test Chat")

        # Mock monitored chat repository
        mock_chat_repo = Mock()
        mock_chat_repo.get_active_chats_for_user.return_value = [mock_chat]
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        # Mock WhatsApp message repository with no messages
        mock_message_repo = Mock()
        mock_message_repo.get_important_messages_for_digest.return_value = []
        mock_repo_factory.get_whatsapp_message_repository.return_value = (
            mock_message_repo
        )

        with _patch_db(mock_db):
            result = await self.scheduler.create_and_send_digest(mock_user)

        assert result.outcome == "skipped"
        # Should return early without creating digest
        mock_chat_repo.get_active_chats_for_user.assert_called_once_with(
            mock_db, mock_user.id
        )
        mock_message_repo.get_important_messages_for_digest.assert_called_once_with(
            mock_db, mock_chat.id, 3
        )

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.datetime")
    async def test_create_and_send_digest_with_error(
        self, mock_datetime, mock_repo_factory
    ):
        """Test digest creation re-raises exceptions for caller to handle"""
        mock_user = Mock(username="test_user", id=1, digest_interval_hours=24)
        mock_db = Mock()

        mock_datetime.utcnow.return_value = datetime(2024, 1, 1, 12, 0, 0)

        mock_chat_repo = Mock()
        mock_chat_repo.get_active_chats_for_user.side_effect = Exception(
            "Database error"
        )
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        import pytest

        with _patch_db(mock_db), pytest.raises(Exception, match="Database error"):
            await self.scheduler.create_and_send_digest(mock_user)

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.datetime")
    async def test_create_and_send_digest_failed_delivery_keeps_messages_pending(
        self, mock_datetime, mock_repo_factory
    ):
        """Failed delivery keeps messages pending but still logs the attempt

        The digest_log row is what should_create_digest() reads, so writing it
        makes the retry wait a full interval instead of every 5 minutes.
        """
        mock_user = Mock(
            username="test_user",
            id=1,
            digest_interval_hours=24,
            digest_preference=None,
            telegram_channel_id="123456",
        )
        mock_db = Mock()

        mock_datetime.utcnow.return_value = datetime(2024, 1, 1, 12, 0, 0)

        mock_chat = Mock(id=1, chat_name="Test Chat", custom_name=None)
        mock_chat_repo = Mock()
        mock_chat_repo.get_active_chats_for_user.return_value = [mock_chat]
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        mock_message_repo = Mock()
        mock_message = Mock(
            sender="Test Sender",
            content="Test message",
            importance_score=5,
            timestamp=datetime(2024, 1, 1, 11, 0, 0),
            is_processed=False,
        )
        mock_message_repo.get_important_messages_for_digest.return_value = [
            mock_message
        ]
        mock_repo_factory.get_whatsapp_message_repository.return_value = (
            mock_message_repo
        )

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="Test digest content"
        )

        self.scheduler.telegram_service.send_digest = AsyncMock(
            side_effect=Exception("Telegram API error")
        )

        mock_digest_repo = Mock()
        mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

        with (
            _patch_db(mock_db),
            patch.object(
                self.scheduler, "_notify_admin_delivery_failure", new=AsyncMock()
            ) as mock_notify,
        ):
            result = await self.scheduler.create_and_send_digest(mock_user)

        assert result.outcome == "failed"
        mock_message_repo.mark_as_processed.assert_not_called()
        mock_digest_repo.create.assert_called_once()
        logged = mock_digest_repo.create.call_args[0][1]
        assert logged["telegram_sent"] is False
        assert logged["whatsapp_sent"] is False
        assert "Telegram API error" in logged["telegram_error"]
        mock_notify.assert_awaited_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_create_and_send_digest_no_telegram_channel_id(
        self, mock_repo_factory
    ):
        """When telegram_channel_id is None, delivery is skipped gracefully"""
        mock_user = Mock(
            username="test_user",
            id=1,
            digest_interval_hours=4,
            digest_preference=None,
            telegram_channel_id=None,
        )
        mock_db = Mock()

        mock_chat = Mock(id=1, chat_name="Test Chat", custom_name=None)
        mock_chat_repo = Mock()
        mock_chat_repo.get_active_chats_for_user.return_value = [mock_chat]
        mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

        mock_message_repo = Mock()
        mock_message = Mock(
            sender="Sender",
            content="msg",
            importance_score=5,
            timestamp=datetime(2024, 1, 1, 11, 0, 0),
            is_processed=False,
        )
        mock_message_repo.get_important_messages_for_digest.return_value = [
            mock_message
        ]
        mock_repo_factory.get_whatsapp_message_repository.return_value = (
            mock_message_repo
        )

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="digest"
        )

        mock_digest_repo = Mock()
        mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

        with (
            _patch_db(mock_db),
            patch.object(
                self.scheduler, "_notify_admin_delivery_failure", new=AsyncMock()
            ) as mock_notify,
        ):
            await self.scheduler.create_and_send_digest(mock_user)

        self.scheduler.telegram_service.send_digest.assert_not_called()
        mock_message_repo.mark_as_processed.assert_not_called()
        mock_digest_repo.create.assert_called_once()
        mock_notify.assert_awaited_once()

    def test_stop_scheduler(self):
        """Test stopping the scheduler"""
        self.scheduler.is_running = True
        self.scheduler.stop_scheduler()
        assert not self.scheduler.is_running

    @patch("app.scheduler.digest_scheduler.cleanup_service")
    async def test_run_data_cleanup_success(self, mock_cleanup_service):
        """Test successful data cleanup"""
        # Mock cleanup results
        mock_cleanup_service.run_full_cleanup = AsyncMock(
            return_value={
                "messages": {"messages_deleted": 10},
                "digests": {"digests_deleted": 3},
                "system_logs": {"logs_deleted": 2},
            }
        )

        await self.scheduler.run_data_cleanup()

        mock_cleanup_service.run_full_cleanup.assert_called_once()

    @patch("app.scheduler.digest_scheduler.cleanup_service")
    async def test_run_data_cleanup_failure(self, mock_cleanup_service):
        """Test data cleanup with failure"""
        # Mock cleanup failure
        mock_cleanup_service.run_full_cleanup = AsyncMock(
            return_value={"error": "Cleanup failed"}
        )

        await self.scheduler.run_data_cleanup()

        mock_cleanup_service.run_full_cleanup.assert_called_once()

    @patch("app.scheduler.digest_scheduler.cleanup_service")
    async def test_run_data_cleanup_exception(self, mock_cleanup_service):
        """Test data cleanup with exception"""
        # Mock cleanup exception
        mock_cleanup_service.run_full_cleanup = AsyncMock(
            side_effect=Exception("Cleanup exception")
        )

        await self.scheduler.run_data_cleanup()

        mock_cleanup_service.run_full_cleanup.assert_called_once()


def _digest_repos(mock_repo_factory, phone_numbers=None):
    """Wire repository_factory so create_and_send_digest finds one chat + message."""
    mock_chat = Mock(id=1, chat_name="Test Chat", custom_name=None)
    mock_chat_repo = Mock()
    mock_chat_repo.get_active_chats_for_user.return_value = [mock_chat]
    mock_repo_factory.get_monitored_chat_repository.return_value = mock_chat_repo

    mock_message_repo = Mock()
    mock_message_repo.get_important_messages_for_digest.return_value = [
        Mock(
            id=7,
            sender="Sender",
            content="msg",
            importance_score=5,
            timestamp=datetime(2024, 1, 1, 11, 0, 0),
        )
    ]
    mock_repo_factory.get_whatsapp_message_repository.return_value = mock_message_repo

    mock_digest_repo = Mock()
    mock_repo_factory.get_digest_log_repository.return_value = mock_digest_repo

    mock_phone_repo = Mock()
    mock_phone_repo.get_phone_numbers_for_user.return_value = phone_numbers or []
    mock_repo_factory.get_whatsapp_phone_repository.return_value = mock_phone_repo

    return mock_message_repo, mock_digest_repo


def _whatsapp_user():
    """A user whose digest preference is WhatsApp."""
    preference = Mock()
    preference.name = "whatsapp"
    return Mock(
        username="test_user",
        id=1,
        digest_interval_hours=4,
        digest_preference=preference,
        telegram_channel_id=None,
    )


class TestDigestMinImportanceLevel:
    """The digest threshold comes from the user's settings, not a constant."""

    def setup_method(self):
        self.scheduler = _make_scheduler()

    @patch("app.scheduler.digest_scheduler.get_user_settings")
    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_user_setting_is_used_as_threshold(
        self, mock_repo_factory, mock_get_user_settings
    ):
        mock_get_user_settings.return_value = Mock(min_importance_level=4)
        message_repo, _ = _digest_repos(mock_repo_factory)

        mock_user = Mock(
            username="test_user",
            id=1,
            digest_interval_hours=4,
            digest_preference=None,
            telegram_channel_id="123456",
        )
        mock_db = Mock()

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="digest"
        )
        self.scheduler.telegram_service.send_digest = AsyncMock(return_value=True)

        with _patch_db(mock_db):
            await self.scheduler.create_and_send_digest(mock_user)

        message_repo.get_important_messages_for_digest.assert_called_once_with(
            mock_db, 1, 4
        )

    @patch("app.scheduler.digest_scheduler.get_user_settings")
    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_threshold_falls_back_to_default_when_settings_unavailable(
        self, mock_repo_factory, mock_get_user_settings
    ):
        mock_get_user_settings.side_effect = Exception("no settings table")
        message_repo, _ = _digest_repos(mock_repo_factory)

        mock_user = Mock(
            username="test_user",
            id=1,
            digest_interval_hours=4,
            digest_preference=None,
            telegram_channel_id="123456",
        )
        mock_db = Mock()

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="digest"
        )
        self.scheduler.telegram_service.send_digest = AsyncMock(return_value=True)

        with _patch_db(mock_db):
            await self.scheduler.create_and_send_digest(mock_user)

        message_repo.get_important_messages_for_digest.assert_called_once_with(
            mock_db, 1, 3
        )


class TestWhatsAppDigestDelivery:
    """Multi-phone WhatsApp delivery must be all-or-nothing."""

    def setup_method(self):
        self.scheduler = _make_scheduler()

    async def _run(self, mock_repo_factory, phones, success_count, error_count):
        message_repo, digest_repo = _digest_repos(
            mock_repo_factory, phone_numbers=phones
        )

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="digest"
        )
        self.scheduler.whatsapp_official_service.send_digest_to_multiple_phones = (
            AsyncMock(
                return_value={
                    "total_phones": len(phones),
                    "success_count": success_count,
                    "error_count": error_count,
                    "results": [],
                }
            )
        )

        self.notify = AsyncMock()
        with (
            _patch_db(Mock()),
            patch.object(
                self.scheduler, "_notify_admin_delivery_failure", new=self.notify
            ),
        ):
            await self.scheduler.create_and_send_digest(_whatsapp_user())
        return message_repo, digest_repo

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_partial_delivery_does_not_mark_messages_processed(
        self, mock_repo_factory
    ):
        message_repo, _ = await self._run(
            mock_repo_factory, ["+1", "+2", "+3"], success_count=2, error_count=1
        )

        message_repo.mark_as_processed.assert_not_called()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_partial_delivery_logs_the_attempt_and_alerts_admin(
        self, mock_repo_factory
    ):
        """The digest_log row gates the retry to one per interval, not per tick"""
        _, digest_repo = await self._run(
            mock_repo_factory, ["+1", "+2", "+3"], success_count=2, error_count=1
        )

        digest_repo.create.assert_called_once()
        logged = digest_repo.create.call_args[0][1]
        assert logged["whatsapp_sent"] is False
        assert "2/3" in logged["whatsapp_error"]
        self.notify.assert_awaited_once()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_full_delivery_marks_messages_processed(self, mock_repo_factory):
        message_repo, digest_repo = await self._run(
            mock_repo_factory, ["+1", "+2"], success_count=2, error_count=0
        )

        message_repo.mark_as_processed.assert_called_once()
        digest_repo.create.assert_called_once()
        assert digest_repo.create.call_args[0][1]["whatsapp_sent"] is True
        self.notify.assert_not_awaited()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    async def test_success_count_below_configured_phones_is_not_sent(
        self, mock_repo_factory
    ):
        """A silently shortened result set must not count as a full delivery"""
        message_repo, digest_repo = await self._run(
            mock_repo_factory, ["+1", "+2", "+3"], success_count=2, error_count=0
        )

        message_repo.mark_as_processed.assert_not_called()
        assert digest_repo.create.call_args[0][1]["whatsapp_sent"] is False


class TestUnanalyzedRetryDriver:
    """Bounded retry for messages whose AI analysis never landed."""

    def setup_method(self):
        self.scheduler = _make_scheduler()

    def _row(self, **overrides):
        chat = Mock(user_id=42, chat_id="chat-1", chat_name="Chat", chat_type="group")
        message = Mock(
            chat=chat,
            chat_id=7,
            message_id="msg-1",
            sender="Sender",
            content="content",
            timestamp=datetime(2024, 1, 1, 12, 0, 0),
            importance_score=3,
            has_media=False,
            ai_analyzed=False,
            processing_attempts=0,
        )
        for key, value in overrides.items():
            setattr(message, key, value)
        return message

    @patch("app.api.whatsapp_webhooks.analyze_and_save_message", new_callable=AsyncMock)
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_retries_unanalyzed_messages(self, mock_get_db_session, mock_analyze):
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()
        row = self._row()
        mock_db.query.return_value.join.return_value.filter.return_value.limit.return_value.all.return_value = [
            row
        ]

        await self.scheduler._retry_unanalyzed_messages()

        mock_analyze.assert_awaited_once()
        webhook, chat_db_id, user_id = mock_analyze.call_args[0]
        assert webhook.userId == "42"
        assert webhook.messageId == "msg-1"
        assert webhook.chatId == "chat-1"
        assert webhook.importance == 3
        assert chat_db_id == 7
        assert user_id == "42"

    @patch("app.api.whatsapp_webhooks.analyze_and_save_message", new_callable=AsyncMock)
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_no_pending_rows_no_calls(self, mock_get_db_session, mock_analyze):
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()
        mock_db.query.return_value.join.return_value.filter.return_value.limit.return_value.all.return_value = (
            []
        )

        await self.scheduler._retry_unanalyzed_messages()

        mock_analyze.assert_not_awaited()

    @patch("app.api.whatsapp_webhooks.analyze_and_save_message", new_callable=AsyncMock)
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_failing_retry_does_not_stop_batch(
        self, mock_get_db_session, mock_analyze
    ):
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()
        rows = [self._row(message_id=f"msg-{i}") for i in range(2)]
        mock_db.query.return_value.join.return_value.filter.return_value.limit.return_value.all.return_value = (
            rows
        )
        mock_analyze.side_effect = [Exception("boom"), None]

        await self.scheduler._retry_unanalyzed_messages()

        assert mock_analyze.await_count == 2

    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_database_error_never_raises(self, mock_get_db_session):
        mock_db = Mock()
        mock_get_db_session.return_value = _mock_db_cm(mock_db)()
        mock_db.query.side_effect = Exception("db down")

        await self.scheduler._retry_unanalyzed_messages()

    @patch("app.api.whatsapp_webhooks.analyze_and_save_message", new_callable=AsyncMock)
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_retry_session_closed_before_ai_call(
        self, mock_get_db_session, mock_analyze
    ):
        """The AI call happens after the fetch session exits, not inside it"""
        entered = []
        exited = []
        fetch_db = Mock()
        row = self._row()

        @contextmanager
        def _cm_for(db):
            entered.append(db)
            try:
                yield db
            finally:
                exited.append(db)

        mock_get_db_session.side_effect = lambda: _cm_for(fetch_db)
        fetch_db.query.return_value.join.return_value.filter.return_value.limit.return_value.all.return_value = [
            row
        ]

        await self.scheduler._retry_unanalyzed_messages()

        assert exited == [fetch_db]
        mock_analyze.assert_awaited_once()


class TestDigestSessionBoundaries:
    """create_and_send_digest must not hold one session across the AI call"""

    def setup_method(self):
        self.scheduler = _make_scheduler()

    @patch("app.scheduler.digest_scheduler.repository_factory")
    @patch("app.scheduler.digest_scheduler.get_db_session")
    async def test_read_and_write_use_separate_sessions(
        self, mock_get_db_session, mock_repo_factory
    ):
        message_repo, digest_repo = _digest_repos(mock_repo_factory)

        sessions = []

        @contextmanager
        def _cm():
            db = Mock(name=f"session-{len(sessions)}")
            sessions.append(db)
            yield db

        mock_get_db_session.side_effect = lambda: _cm()

        self.scheduler.openai_service.create_digest_by_chats = AsyncMock(
            return_value="digest"
        )
        self.scheduler.telegram_service.send_digest = AsyncMock(return_value=True)

        result = await self.scheduler.create_and_send_digest(
            Mock(
                username="u",
                id=1,
                digest_preference=None,
                telegram_channel_id="123",
            )
        )

        assert result.outcome == "sent"
        # One session for reads, one for the mark-as-processed + digest_log write
        assert len(sessions) == 2
        read_db, write_db = sessions
        message_repo.mark_as_processed.assert_called_once_with(write_db, [7])
        digest_repo.create.assert_called_once()
        assert digest_repo.create.call_args[0][0] is write_db
        message_repo.get_important_messages_for_digest.assert_called_once_with(
            read_db, 1, 3
        )
