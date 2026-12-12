"""Application configuration and environment management."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - fallback when dotenv is not yet installed
    def load_dotenv(dotenv_path: Path | str | None = None, override: bool = False) -> bool:
        if not dotenv_path:
            return False
        path = Path(dotenv_path)
        if not path.exists():
            return False
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if override or key not in os.environ:
                os.environ[key] = val
        return True

from config.constants import DEFAULT_EXECUTION_CONFIG

BASE_DIR = Path(__file__).resolve().parent.parent


def _parse_bool(value: str | bool | None, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_int(value: str | int | None, default: int) -> int:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _parse_float(value: str | float | None, default: float) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class Settings:
    """Centralized runtime settings loaded from `.env` and defaults."""

    base_dir: Path = field(default=BASE_DIR)
    app_env: str = "development"
    log_level: str = "INFO"
    max_upload_size_mb: int = 25

    database_path: Path = field(default_factory=lambda: BASE_DIR / "data" / "autofiller.db")
    upload_dir: Path = field(default_factory=lambda: BASE_DIR / "data" / "uploads")
    log_file: Path = field(default_factory=lambda: BASE_DIR / "logs" / "app.log")

    playwright_browser: str = "chromium"
    playwright_channel: str = "auto"
    playwright_executable_path: str = ""
    playwright_headless: bool = True
    browser_timeout_ms: int = 30000
    submission_delay_sec: float = 1.5
    max_retries: int = 2
    stop_on_error: bool = False

    google_credentials_path: Path = field(
        default_factory=lambda: BASE_DIR / "data" / "google_credentials.json"
    )

    def __post_init__(self) -> None:
        self.database_path = self._resolve_path(self.database_path)
        self.upload_dir = self._resolve_path(self.upload_dir)
        self.log_file = self._resolve_path(self.log_file)
        self.google_credentials_path = self._resolve_path(self.google_credentials_path)
        self.ensure_directories()

    def _resolve_path(self, path_value: Path | str) -> Path:
        path = Path(path_value)
        if not path.is_absolute():
            return (self.base_dir / path).resolve()
        return path

    def ensure_directories(self) -> None:
        """Create required data, upload, and log directories if missing."""
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        self.log_file.parent.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> Settings:
        """Load configuration from `.env` file and environment variables."""
        target_env = env_path or (BASE_DIR / ".env")
        if target_env.exists():
            load_dotenv(dotenv_path=target_env, override=False)

        return cls(
            app_env=os.getenv("APP_ENV", "development"),
            log_level=os.getenv("LOG_LEVEL", str(DEFAULT_EXECUTION_CONFIG["log_level"])).upper(),
            max_upload_size_mb=_parse_int(
                os.getenv("MAX_UPLOAD_SIZE_MB"),
                int(DEFAULT_EXECUTION_CONFIG["max_upload_size_mb"]),  # type: ignore[arg-type]
            ),
            database_path=Path(os.getenv("DATABASE_PATH", "data/autofiller.db")),
            upload_dir=Path(os.getenv("UPLOAD_DIR", "data/uploads")),
            log_file=Path(os.getenv("LOG_FILE", "logs/app.log")),
            playwright_browser=os.getenv(
                "PLAYWRIGHT_BROWSER",
                str(DEFAULT_EXECUTION_CONFIG["browser_engine"]),
            ),
            playwright_channel=os.getenv(
                "PLAYWRIGHT_CHANNEL",
                str(DEFAULT_EXECUTION_CONFIG["browser_channel"]),
            ),
            playwright_executable_path=os.getenv("PLAYWRIGHT_EXECUTABLE_PATH", "").strip(),
            playwright_headless=_parse_bool(
                os.getenv("PLAYWRIGHT_HEADLESS"),
                bool(DEFAULT_EXECUTION_CONFIG["headless"]),
            ),
            browser_timeout_ms=_parse_int(
                os.getenv("BROWSER_TIMEOUT_MS"),
                int(DEFAULT_EXECUTION_CONFIG["browser_timeout_ms"]),  # type: ignore[arg-type]
            ),
            submission_delay_sec=_parse_float(
                os.getenv("SUBMISSION_DELAY_SEC"),
                float(DEFAULT_EXECUTION_CONFIG["submission_delay_sec"]),  # type: ignore[arg-type]
            ),
            max_retries=_parse_int(
                os.getenv("MAX_RETRIES"),
                int(DEFAULT_EXECUTION_CONFIG["max_retries"]),  # type: ignore[arg-type]
            ),
            google_credentials_path=Path(
                os.getenv("GOOGLE_CREDENTIALS_PATH", "data/google_credentials.json")
            ),
        )

    def apply_overrides(self, overrides: dict[str, Any]) -> Settings:
        """Apply persisted database setting overrides on top of environment defaults."""
        if "browser_engine" in overrides and overrides["browser_engine"]:
            self.playwright_browser = str(overrides["browser_engine"])
        if "browser_channel" in overrides and overrides["browser_channel"] is not None:
            self.playwright_channel = str(overrides["browser_channel"]).strip() or "auto"
        if "browser_executable_path" in overrides and overrides["browser_executable_path"] is not None:
            self.playwright_executable_path = str(overrides["browser_executable_path"]).strip()
        if "headless" in overrides:
            self.playwright_headless = _parse_bool(overrides["headless"], self.playwright_headless)
        if "browser_timeout_ms" in overrides:
            self.browser_timeout_ms = _parse_int(
                overrides["browser_timeout_ms"], self.browser_timeout_ms
            )
        if "submission_delay_sec" in overrides:
            self.submission_delay_sec = _parse_float(
                overrides["submission_delay_sec"], self.submission_delay_sec
            )
        if "max_retries" in overrides:
            self.max_retries = _parse_int(overrides["max_retries"], self.max_retries)
        if "max_upload_size_mb" in overrides:
            self.max_upload_size_mb = _parse_int(
                overrides["max_upload_size_mb"], self.max_upload_size_mb
            )
        if "log_level" in overrides and overrides["log_level"]:
            self.log_level = str(overrides["log_level"]).upper()
        if "stop_on_error" in overrides:
            self.stop_on_error = _parse_bool(overrides["stop_on_error"], self.stop_on_error)
        if "google_credentials_path" in overrides and overrides["google_credentials_path"]:
            self.google_credentials_path = self._resolve_path(
                str(overrides["google_credentials_path"])
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        """Serialize active settings for UI display or persistence."""
        return {
            "browser_engine": self.playwright_browser,
            "browser_channel": self.playwright_channel,
            "browser_executable_path": self.playwright_executable_path,
            "headless": self.playwright_headless,
            "browser_timeout_ms": self.browser_timeout_ms,
            "submission_delay_sec": self.submission_delay_sec,
            "max_retries": self.max_retries,
            "max_upload_size_mb": self.max_upload_size_mb,
            "log_level": self.log_level,
            "stop_on_error": self.stop_on_error,
            "google_credentials_path": str(self.google_credentials_path),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings.from_env()
