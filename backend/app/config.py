"""Application configuration loaded from environment / .env file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# Project root = the backend/ folder (one level up from app/)
BACKEND_ROOT = Path(__file__).resolve().parent.parent

# Switchable parts of the app (see Settings.features):
#   whatsapp — /whatsapp/* bridge endpoints + the Telegram approval poller
#   brief    — morning brief (scheduler, /run-now, /history), reminders,
#              Gmail/YouTube flags + channels, /settings page, Google /reauth
#   projects — /projects dashboard
FEATURE_NAMES = ("whatsapp", "brief", "projects")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # LLM
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")

    # Telegram
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")

    # Google
    google_credentials_path: str = Field(
        default="./data/credentials.json", alias="GOOGLE_CREDENTIALS_PATH"
    )
    google_web_credentials_path: str = Field(
        default="./data/credentials_web.json", alias="GOOGLE_WEB_CREDENTIALS_PATH"
    )
    google_token_path: str = Field(default="./data/token.json", alias="GOOGLE_TOKEN_PATH")

    # WhatsApp bridge URL — use http://172.17.0.1:3000 when backend runs in Docker
    whatsapp_bridge_url: str = Field(
        default="http://127.0.0.1:3000", alias="WHATSAPP_BRIDGE_URL"
    )

    # Re-auth secret — protects /reauth from public access
    reauth_secret: str = Field(default="", alias="REAUTH_SECRET")

    # Web UI / API login (see app/auth.py). Generate both with
    # `python scripts/set_admin_password.py`. Empty = everything private
    # stays locked.
    admin_password_hash: str = Field(default="", alias="ADMIN_PASSWORD_HASH")
    session_secret: str = Field(default="", alias="SESSION_SECRET")

    # Gmail filtering
    # Gmail search query for the email agent. By default we exclude the
    # Promotions tab so advertising / marketing mail never reaches the LLM.
    gmail_query: str = Field(
        default="newer_than:2d in:inbox -category:promotions",
        alias="GMAIL_QUERY",
    )
    # Comma-separated case-insensitive substrings. Any sender email whose
    # address contains one of these substrings will be skipped before the
    # LLM call. Useful for the few promotional senders that don't end up
    # in the Promotions tab (e.g. "no-reply@", "marketing@", "newsletter").
    gmail_ignore_from: str = Field(default="", alias="GMAIL_IGNORE_FROM")

    # App
    app_timezone: str = Field(default="America/New_York", alias="APP_TIMEZONE")
    app_db_url: str = Field(default="sqlite:///./data/agentic.db", alias="APP_DB_URL")
    app_log_level: str = Field(default="INFO", alias="APP_LOG_LEVEL")
    app_brief_hour: int = Field(default=8, alias="APP_BRIEF_HOUR")
    app_brief_minute: int = Field(default=0, alias="APP_BRIEF_MINUTE")

    # Commit the running image was built from (baked in by deploy.sh via the
    # Dockerfile's GIT_SHA build arg). The CD smoke test compares it to the
    # pushed commit, so a deploy that silently kept the old container fails.
    git_sha: str = Field(default="dev", alias="GIT_SHA")

    # Public demo instance (demo.alphatronex.com): sample data, no login, no
    # integrations. See app/demo.py.
    demo_mode: bool = Field(default=False, alias="DEMO_MODE")

    # Which parts of the app are switched on: a comma-separated subset of
    # FEATURE_NAMES, or "all". Anything left out is not scheduled, not polled
    # and its routes return 404. Default: only the WhatsApp bridge (incoming
    # DMs -> AI suggestion -> Telegram approval -> reply, plus bridge alerts).
    features: str = Field(default="whatsapp", alias="FEATURES")

    def feature_enabled(self, name: str) -> bool:
        """True if `name` (one of FEATURE_NAMES) is switched on."""
        if name not in FEATURE_NAMES:
            raise ValueError(f"unknown feature {name!r}")
        wanted = {f.strip().lower() for f in self.features.split(",") if f.strip()}
        if "all" in wanted:
            return True
        if self.demo_mode and name != "whatsapp":
            # The public demo only exists to show the brief/settings/projects
            # UI on sample data; it never has WhatsApp or real integrations.
            return True
        return name in wanted

    def resolve_path(self, value: str) -> Path:
        """Resolve a possibly-relative path against the backend root."""
        p = Path(value)
        if not p.is_absolute():
            p = BACKEND_ROOT / p
        return p

    @property
    def google_credentials_file(self) -> Path:
        return self.resolve_path(self.google_credentials_path)

    @property
    def google_web_credentials_file(self) -> Path:
        return self.resolve_path(self.google_web_credentials_path)

    @property
    def google_token_file(self) -> Path:
        return self.resolve_path(self.google_token_path)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
