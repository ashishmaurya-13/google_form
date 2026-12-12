"""Application-wide constants, enums, and URL patterns."""

from enum import StrEnum

APP_NAME = "Smart Google Form Auto-Filler"
APP_VERSION = "1.0.0"
APP_PHASE = "Release · Complete Automation Suite"
APP_TAGLINE = "Intelligent Google Form Inspection & Batch Submission Platform"

NAV_PAGES: tuple[str, ...] = (
    "Dashboard",
    "New Automation",
    "Form Analysis",
    "Data Mapping",
    "Run Automation",
    "Execution History",
    "Settings",
)

NAV_ICONS: dict[str, str] = {
    "Dashboard": "📊",
    "New Automation": "✨",
    "Form Analysis": "🔍",
    "Data Mapping": "🔗",
    "Run Automation": "🚀",
    "Execution History": "📜",
    "Settings": "⚙️",
}


class AutomationStatus(StrEnum):
    """Lifecycle status for a configured automation job."""

    DRAFT = "draft"
    READY = "ready"
    ANALYZING = "analyzing"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"


class RecordStatus(StrEnum):
    """Execution status for an individual spreadsheet row."""

    PENDING = "pending"
    SUCCESS = "success"
    FAILED = "failed"
    SKIPPED = "skipped"


class BrowserStatus(StrEnum):
    """Runtime status for the Playwright browser manager."""

    DISCONNECTED = "disconnected"
    READY = "ready"
    ACTIVE = "active"
    UNAVAILABLE = "unavailable"
    ERROR = "error"


class SourceType(StrEnum):
    """Supported spreadsheet data sources."""

    EXCEL_UPLOAD = "excel_upload"
    CSV_UPLOAD = "csv_upload"
    GOOGLE_SHEETS = "google_sheets"


AUTOMATION_STATUSES = tuple(s.value for s in AutomationStatus)
RECORD_STATUSES = tuple(s.value for s in RecordStatus)
BROWSER_STATUSES = tuple(s.value for s in BrowserStatus)

SUPPORTED_SPREADSHEET_EXTENSIONS: tuple[str, ...] = (".xlsx", ".xls", ".csv")
SUPPORTED_BROWSER_ENGINES: tuple[str, ...] = ("chromium", "firefox", "webkit")
SUPPORTED_BROWSER_CHANNELS: tuple[str, ...] = ("auto", "default", "msedge", "chrome")
SUPPORTED_LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR")

GOOGLE_SHEETS_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/spreadsheets.readonly",
)

# Regex patterns for Google Forms and Google Sheets URLs
GOOGLE_FORM_PATTERNS: tuple[str, ...] = (
    r"^https?://docs\.google\.com/forms/d/e/(?P<form_id>[A-Za-z0-9_-]+)(?:/[a-zA-Z0-9_-]+)?/?(?:\?.*)?$",
    r"^https?://docs\.google\.com/forms/d/(?P<form_id>[A-Za-z0-9_-]+)(?:/[a-zA-Z0-9_-]+)?/?(?:\?.*)?$",
    r"^https?://forms\.gle/(?P<form_id>[A-Za-z0-9_-]+)/?(?:\?.*)?$",
)

GOOGLE_SHEET_PATTERN: str = (
    r"^https?://docs\.google\.com/spreadsheets/d/(?P<spreadsheet_id>[A-Za-z0-9_-]+)"
    r"(?:/[^?#]*)?(?:\?[^#]*)?(?:#.*)?$"
)

DEFAULT_EXECUTION_CONFIG: dict[str, object] = {
    "browser_engine": "chromium",
    "browser_channel": "auto",
    "browser_executable_path": "",
    "headless": True,
    "browser_timeout_ms": 30000,
    "submission_delay_sec": 1.5,
    "max_retries": 2,
    "max_upload_size_mb": 25,
    "log_level": "INFO",
    "stop_on_error": False,
}

SUPPORTED_QUESTION_TYPES: tuple[str, ...] = (
    "short_answer",
    "paragraph",
    "multiple_choice",
    "checkboxes",
    "dropdown",
    "date",
    "time",
    "linear_scale",
    "rating",
    "multiple_choice_grid",
    "checkbox_grid",
    "file_upload",
    "unknown",
)

class ConfidenceLevel(StrEnum):
    """Confidence tiers for automatic column-to-question mappings."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class MappingStatus(StrEnum):
    """Lifecycle status of an individual field mapping."""

    AUTO_MAPPED = "AUTO_MAPPED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    MANUAL = "MANUAL"
    SKIPPED_OPTIONAL = "SKIPPED_OPTIONAL"
    UNMAPPED = "UNMAPPED"


class RecordReadinessStatus(StrEnum):
    """Submission readiness status for a validated spreadsheet record."""

    READY = "READY"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    INVALID = "INVALID"
    SKIPPED = "SKIPPED"


class SubmissionOutcome(StrEnum):
    """Observable outcome of filling and submitting a single record."""

    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    SKIPPED = "SKIPPED"


class ExecutionSessionStatus(StrEnum):
    """Lifecycle status of an execution session."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    STOPPED = "stopped"
    COMPLETED = "completed"
    FAILED = "failed"


DEVELOPMENT_ROADMAP: list[dict[str, str]] = [
    {
        "phase": "Prompt 1",
        "title": "Project Foundation & SaaS UI",
        "status": "Completed",
        "description": "Modular architecture, SQLite persistence, input validation, file upload, and config management.",
    },
    {
        "phase": "Prompt 2",
        "title": "Form Inspection Engine",
        "status": "Completed",
        "description": "Playwright-powered Google Form question, section, option, and validation extraction.",
    },
    {
        "phase": "Prompt 3",
        "title": "Intelligent Field Mapping",
        "status": "Completed",
        "description": "Automatic column-to-question matching with confidence scoring and manual override UI.",
    },
    {
        "phase": "Prompt 4",
        "title": "Form Filling & Validation Engine",
        "status": "Completed",
        "description": "Automated filling across text, choice, dropdown, grid, date, and multi-page form flows.",
    },
    {
        "phase": "Prompt 5",
        "title": "Batch Execution & Analytics",
        "status": "Completed",
        "description": "Sequential batch runner, retries, rate limiting, live progress tracking, and exportable reports.",
    },
]
