"""Application configuration."""
import os
from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def _integer_setting(name: str, default: int, minimum: int, maximum: int) -> int:
    value = os.getenv(name, str(default)).strip()
    try:
        parsed = int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer.") from None
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}.")
    return parsed


class Settings:
    def __init__(self) -> None:
        self.AI_PROVIDER = os.getenv("AI_PROVIDER", "ollama").strip().casefold()
        self.AI_ENABLED = os.getenv("AI_ENABLED", "true").strip().casefold()
        self.AI_TIMEOUT_SECONDS = str(_integer_setting(
            "AI_TIMEOUT_SECONDS",
            180,
            1,
            1800,
        ))
        self.OLLAMA_CONNECT_TIMEOUT_SECONDS = _integer_setting(
            "OLLAMA_CONNECT_TIMEOUT_SECONDS",
            10,
            1,
            300,
        )
        self.OLLAMA_READ_TIMEOUT_SECONDS = _integer_setting(
            "OLLAMA_READ_TIMEOUT_SECONDS",
            180,
            1,
            1800,
        )
        self.OLLAMA_WRITE_TIMEOUT_SECONDS = _integer_setting(
            "OLLAMA_WRITE_TIMEOUT_SECONDS",
            30,
            1,
            600,
        )
        self.OLLAMA_POOL_TIMEOUT_SECONDS = _integer_setting(
            "OLLAMA_POOL_TIMEOUT_SECONDS",
            10,
            1,
            300,
        )
        self.OLLAMA_THINK = os.getenv("OLLAMA_THINK", "false").strip().casefold()
        self.OLLAMA_BASE_URL = os.getenv(
            "OLLAMA_BASE_URL",
            "http://localhost:11434",
        ).strip()
        self.OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:1.7b").strip()
        self.SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com").strip()
        self.SMTP_PORT = os.getenv("SMTP_PORT", "587").strip()
        self.SMTP_USERNAME = (
            os.getenv("SMTP_USERNAME") or os.getenv("SMTP_USER", "")
        ).strip()
        self.SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
        self.EMAIL_FROM = os.getenv("EMAIL_FROM", "").strip()
        self.PROJECT_MANAGER_EMAIL = (
            os.getenv("PROJECT_MANAGER_EMAIL") or os.getenv("PM_EMAIL", "")
        ).strip()
        self.EMAIL_ENABLED = os.getenv("EMAIL_ENABLED", "false").strip().casefold()
        self.TIMEZONE = (
            os.getenv("TIMEZONE") or os.getenv("APP_TIMEZONE") or "Asia/Kolkata"
        ).strip()
        self.APP_TIMEZONE = self.TIMEZONE
        self.ALERT_DAYS = _integer_setting("ALERT_DAYS", 30, 1, 3650)
        self.SCHEDULE_HOUR = _integer_setting("SCHEDULE_HOUR", 9, 0, 23)
        self.SCHEDULE_MINUTE = _integer_setting("SCHEDULE_MINUTE", 0, 0, 59)
        self.LICENSEIQ_API_TOKEN = os.getenv("LICENSEIQ_API_TOKEN", "").strip()

settings = Settings()
