"""Structured application logging configuration and log reader."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config.settings import get_settings

LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_CONFIGURED = False


def configure_logging(
    log_file: Path | None = None,
    level: str | None = None,
    force: bool = False,
) -> logging.Logger:
    """Configure root application logger with rotating file and console handlers."""
    global _CONFIGURED
    settings = get_settings()
    target_file = Path(log_file or settings.log_file)
    target_level_name = (level or settings.log_level or "INFO").upper()
    target_level = getattr(logging, target_level_name, logging.INFO)

    root_logger = logging.getLogger("autofiller")
    if _CONFIGURED and not force:
        root_logger.setLevel(target_level)
        return root_logger

    target_file.parent.mkdir(parents=True, exist_ok=True)

    # Clear existing handlers when reconfiguring
    for handler in list(root_logger.handlers):
        root_logger.removeHandler(handler)
        handler.close()

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=DATE_FORMAT)

    file_handler = RotatingFileHandler(
        filename=target_file,
        maxBytes=5 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    file_handler.setLevel(target_level)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    console_handler.setLevel(target_level)

    root_logger.setLevel(target_level)
    root_logger.addHandler(file_handler)
    root_logger.addHandler(console_handler)
    root_logger.propagate = False

    _CONFIGURED = True
    return root_logger


def get_logger(name: str) -> logging.Logger:
    """Return a namespaced logger under `autofiller`."""
    configure_logging()
    clean_name = name.removeprefix("autofiller.")
    return logging.getLogger(f"autofiller.{clean_name}")


def read_recent_logs(log_file: Path | None = None, limit: int = 100) -> list[str]:
    """Read the last `limit` lines from the application log file."""
    target_file = Path(log_file or get_settings().log_file)
    if not target_file.exists():
        return []
    try:
        lines = target_file.read_text(encoding="utf-8", errors="replace").splitlines()
        return lines[-limit:] if limit > 0 else lines
    except OSError:
        return []
