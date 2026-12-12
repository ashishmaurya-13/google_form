"""Configuration package for Smart Google Form Auto-Filler."""

from config.constants import (
    APP_NAME,
    APP_TAGLINE,
    APP_VERSION,
    AUTOMATION_STATUSES,
    BROWSER_STATUSES,
    NAV_PAGES,
    RECORD_STATUSES,
    SUPPORTED_BROWSER_ENGINES,
    SUPPORTED_SPREADSHEET_EXTENSIONS,
)
from config.settings import Settings, get_settings

__all__ = [
    "APP_NAME",
    "APP_TAGLINE",
    "APP_VERSION",
    "AUTOMATION_STATUSES",
    "BROWSER_STATUSES",
    "NAV_PAGES",
    "RECORD_STATUSES",
    "SUPPORTED_BROWSER_ENGINES",
    "SUPPORTED_SPREADSHEET_EXTENSIONS",
    "Settings",
    "get_settings",
]
