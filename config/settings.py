import os

# Substrings that mark a secret as a shipped placeholder rather than a real
# value. Compared case-insensitively.
FORBIDDEN_SECRET_MARKERS = ("your-secret", "change", "changeme", "example")

SECRET_KEY_MIN_LENGTH = 32
ADMIN_PASSWORD_MIN_LENGTH = 12


def _is_placeholder_secret(value: str) -> bool:
    """Whether a configured secret is a known placeholder string."""
    lowered = value.lower()
    return any(marker in lowered for marker in FORBIDDEN_SECRET_MARKERS)


# Load environment variables from .env file
try:
    from dotenv import load_dotenv

    # Prefer explicit TEST_ENV_FILE if set; otherwise load .env
    test_env_file = os.getenv("TEST_ENV_FILE")
    if test_env_file and os.path.exists(test_env_file):
        load_dotenv(test_env_file)
    else:
        load_dotenv()
except ImportError:
    pass


class Settings:
    """Settings class."""

    def __init__(self):
        """Initialize the class."""
        # Main settings
        self.DEBUG = os.getenv("DEBUG", "false").lower() == "true"
        self.LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

        # Database
        database_url = os.getenv(
            "DATABASE_URL", "postgresql://user:password@localhost:5432/whatsapp_digest"
        )
        # Fix old postgres:// format to postgresql://
        if database_url.startswith("postgres://"):
            database_url = database_url.replace("postgres://", "postgresql://", 1)
        self.DATABASE_URL = database_url

        # OpenAI
        self.OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
        # Digest generation: the go-to model for everyday work.
        self.OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-6.2-sol")
        # Importance scoring and translation are small, repeatable tasks: the
        # cheapest current model answers them without spending reasoning tokens.
        self.OPENAI_IMPORTANCE_MODEL = os.getenv(
            "OPENAI_IMPORTANCE_MODEL", "gpt-6-luna"
        )
        self.OPENAI_TRANSLATE_MODEL = os.getenv("OPENAI_TRANSLATE_MODEL", "gpt-6-luna")
        self.OPENAI_MAX_TOKENS = int(os.getenv("OPENAI_MAX_TOKENS", "1000"))
        self.OPENAI_TEMPERATURE = float(os.getenv("OPENAI_TEMPERATURE", "0.3"))

        # Media understanding: the bridge can attach base64 image/audio to a
        # message webhook; the API describes or transcribes it so the message
        # can be scored and reach the digest. Media bytes are never stored.
        self.MEDIA_DESCRIPTION_ENABLED = (
            os.getenv("MEDIA_DESCRIPTION_ENABLED", "true").lower() == "true"
        )
        self.MEDIA_MAX_BYTES = int(os.getenv("MEDIA_MAX_BYTES", "8388608"))
        # Vision model for image descriptions. Empty means "use
        # OPENAI_IMPORTANCE_MODEL"; when the API reports that model cannot take
        # image input the client retries with OPENAI_MODEL.
        self.OPENAI_VISION_MODEL = os.getenv("OPENAI_VISION_MODEL", "")
        self.OPENAI_TRANSCRIBE_MODEL = os.getenv("OPENAI_TRANSCRIBE_MODEL", "whisper-1")

        # Telegram
        self.TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
        # Disable SSL verification in DEBUG mode
        default_ssl_verify = "false" if self.DEBUG else "true"
        self.TELEGRAM_SSL_VERIFY = (
            os.getenv("TELEGRAM_SSL_VERIFY", default_ssl_verify).lower() == "true"
        )

        # Signing key for admin session cookies
        self.SECRET_KEY = os.getenv("SECRET_KEY")

        # CORS
        self.CORS_ORIGINS = os.getenv(
            "CORS_ORIGINS",
            "http://localhost:3000,http://localhost:9090,http://localhost:9876",
        ).split(",")

        # Redis for caching
        self.REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        self.REDIS_ENABLED = os.getenv("REDIS_ENABLED", "true").lower() == "true"

        # Performance settings
        self.DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "20"))
        self.DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "30"))

        # Data cleanup settings
        self.CLEANUP_OLD_MESSAGES_DAYS = int(
            os.getenv("CLEANUP_OLD_MESSAGES_DAYS", "30")
        )
        self.CLEANUP_OLD_SYSTEM_LOGS_DAYS = int(
            os.getenv("CLEANUP_OLD_SYSTEM_LOGS_DAYS", "7")
        )

        # WhatsApp settings
        self.WHATSAPP_SESSION_PATH = os.getenv(
            "WHATSAPP_SESSION_PATH", "./whatsapp_sessions"
        )
        self.WHATSAPP_BRIDGE_URL = os.getenv(
            "WHATSAPP_BRIDGE_URL", "http://127.0.0.1:3000"
        )

        # Shared secret the Baileys bridge must present on webhook calls
        self.BRIDGE_WEBHOOK_SECRET = os.getenv("BRIDGE_WEBHOOK_SECRET", "")

        # Bridge metrics alerting: the API polls the bridge's GET /metrics and
        # notifies the admin on Telegram when the counters show trouble.
        self.BRIDGE_ALERTS_ENABLED = (
            os.getenv("BRIDGE_ALERTS_ENABLED", "true").lower() == "true"
        )
        self.BRIDGE_ALERTS_INTERVAL_SECONDS = int(
            os.getenv("BRIDGE_ALERTS_INTERVAL_SECONDS", "300")
        )
        self.BRIDGE_ALERT_OUTBOX_PENDING = int(
            os.getenv("BRIDGE_ALERT_OUTBOX_PENDING", "50")
        )
        self.BRIDGE_ALERT_RECONNECT_DELTA = int(
            os.getenv("BRIDGE_ALERT_RECONNECT_DELTA", "3")
        )
        # Undecryptable drops are counted over a sliding window: one drop per
        # poll is expected noise after a re-pair, a real break is a stream.
        self.BRIDGE_ALERT_UNDECRYPTABLE_DELTA = int(
            os.getenv("BRIDGE_ALERT_UNDECRYPTABLE_DELTA", "10")
        )
        self.BRIDGE_ALERT_UNDECRYPTABLE_WINDOW_SECONDS = int(
            os.getenv("BRIDGE_ALERT_UNDECRYPTABLE_WINDOW_SECONDS", "3600")
        )
        self.BRIDGE_ALERT_UNREACHABLE_POLLS = int(
            os.getenv("BRIDGE_ALERT_UNREACHABLE_POLLS", "3")
        )
        self.BRIDGE_ALERT_COOLDOWN_SECONDS = int(
            os.getenv("BRIDGE_ALERT_COOLDOWN_SECONDS", "3600")
        )

        # OpenAI failure alerting: the account balance cannot be read
        # through the API, so a burst of failed requests is the signal
        # that something is wrong.
        self.OPENAI_ALERT_ENABLED = (
            os.getenv("OPENAI_ALERT_ENABLED", "true").lower() == "true"
        )
        self.OPENAI_ALERT_FAILURE_DELTA = int(
            os.getenv("OPENAI_ALERT_FAILURE_DELTA", "5")
        )

        # WhatsApp Business API settings
        self.WHATSAPP_ACCESS_TOKEN = os.getenv("WHATSAPP_ACCESS_TOKEN")
        self.WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID")

        # Testing settings
        self.TESTING = os.getenv("TEST_ENV_FILE") is not None

        # Admin settings
        self.ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
        self.ADMIN_USER_ID = int(os.getenv("ADMIN_USER_ID", "1"))

        # Server settings
        self.PORT = int(os.getenv("PORT", "9876"))

        # Flag for deferred validation
        self._validated = False

    def validate_required_settings(self):
        """Validation of critical settings (called only when necessary)"""
        if self._validated:
            return

        required_vars = [
            ("OPENAI_API_KEY", self.OPENAI_API_KEY),
            ("TELEGRAM_BOT_TOKEN", self.TELEGRAM_BOT_TOKEN),
            ("SECRET_KEY", self.SECRET_KEY),
        ]

        # Outside DEBUG the bridge webhooks fail closed without a shared
        # secret, so a missing value means silent inbound message loss.
        # The admin UI has no other auth than ADMIN_PASSWORD, so production
        # and test deployments must set one.
        if not self.DEBUG:
            required_vars.append(
                ("BRIDGE_WEBHOOK_SECRET", (self.BRIDGE_WEBHOOK_SECRET or "").strip())
            )
        if not self.DEBUG and not self.TESTING:
            required_vars.append(("ADMIN_PASSWORD", self.ADMIN_PASSWORD))

        missing_vars = []
        for var_name, var_value in required_vars:
            if not var_value or not str(var_value).strip():
                missing_vars.append(var_name)

        if missing_vars:
            raise ValueError(
                f"Missing required environment variables: {', '.join(missing_vars)}"
            )

        self._validate_secret_strength()

        self._validated = True

    def _validate_secret_strength(self):
        """Reject short secrets and known placeholder strings."""
        problems = []

        secret_key = self.SECRET_KEY or ""
        if len(secret_key) < SECRET_KEY_MIN_LENGTH:
            problems.append(
                f"SECRET_KEY must be at least {SECRET_KEY_MIN_LENGTH} characters"
            )
        elif _is_placeholder_secret(secret_key):
            problems.append("SECRET_KEY looks like a placeholder value")

        admin_password = self.ADMIN_PASSWORD or ""
        if admin_password:
            if len(admin_password) < ADMIN_PASSWORD_MIN_LENGTH:
                problems.append(
                    f"ADMIN_PASSWORD must be at least {ADMIN_PASSWORD_MIN_LENGTH} characters"
                )
            elif _is_placeholder_secret(admin_password):
                problems.append("ADMIN_PASSWORD looks like a placeholder value")

        if problems:
            raise ValueError("Invalid secret configuration: " + "; ".join(problems))


# Global settings instance
settings = Settings()
