"""Unit tests for security validation functionality."""

from app.core.validators import SecureMessageInput, SecurityValidators


class TestSecurityValidators:
    """Test security validation functions."""

    def test_validate_username_success(self):
        """Test successful username validation."""
        valid_usernames = ["user123", "test_user", "admin-123"]

        for username in valid_usernames:
            result = SecurityValidators.validate_username(username)
            assert result is True

    def test_validate_username_failure(self):
        """Test failed username validation."""
        invalid_usernames = ["", "ab", "user@123", "user with spaces", "a" * 51]

        for username in invalid_usernames:
            result = SecurityValidators.validate_username(username)
            assert result is False

    def test_validate_email_success(self):
        """Test successful email validation."""
        valid_emails = ["test@example.com", "user.name@domain.co.uk", "admin@test.org"]

        for email in valid_emails:
            result = SecurityValidators.validate_email(email)
            assert result is True

    def test_validate_email_failure(self):
        """Test failed email validation."""
        invalid_emails = [
            "",
            "invalid-email",
            "@domain.com",
            "user@",
            "a" * 101 + "@test.com",
        ]

        for email in invalid_emails:
            result = SecurityValidators.validate_email(email)
            assert result is False

    def test_validate_password_strength_success(self):
        """Test successful password strength validation."""
        strong_passwords = ["Password123!", "MyP@ssw0rd", "Secure#Pass1"]

        for password in strong_passwords:
            result = SecurityValidators.validate_password_strength(password)
            assert result is True

    def test_validate_password_strength_failure(self):
        """Test failed password strength validation."""
        weak_passwords = ["", "123", "password", "PASSWORD", "Pass1"]

        for password in weak_passwords:
            result = SecurityValidators.validate_password_strength(password)
            assert result is False

    def test_sanitize_input_keeps_markup_verbatim(self):
        """Markup is stored as-is; escaping happens at render time."""
        malicious_input = "<script>alert('xss')</script>Hello world"
        sanitized = SecurityValidators.sanitize_input(malicious_input)

        assert sanitized == malicious_input

    def test_sanitize_input_removes_control_characters(self):
        """Only control characters are stripped from input."""
        sanitized = SecurityValidators.sanitize_input("a\x00b\x1fc\x7fd")

        assert sanitized == "abcd"

    def test_sanitize_input_preserves_safe_content(self):
        """Test that safe content is preserved."""
        safe_input = "Hello world! This is a safe message with numbers 123."
        sanitized = SecurityValidators.sanitize_input(safe_input)

        assert sanitized == safe_input

    def test_sanitize_input_respects_max_length(self):
        """Test that input is truncated to max length."""
        long_input = "A" * 2000
        sanitized = SecurityValidators.sanitize_input(long_input, max_length=100)

        assert len(sanitized) <= 100

    def test_secure_message_input_validation(self):
        """Test SecureMessageInput model validation."""
        valid_message = SecureMessageInput(content="Hello world", chat_name="Test Chat")

        assert valid_message.content == "Hello world"
        assert valid_message.chat_name == "Test Chat"

    def test_secure_message_input_sanitization(self):
        """SecureMessageInput keeps text verbatim; only bounds apply."""
        message = SecureMessageInput(
            content="<script>alert('xss')</script>Hello", chat_name="<b>Test</b> Chat"
        )

        assert message.content == "<script>alert('xss')</script>Hello"
        assert message.chat_name == "<b>Test</b> Chat"
