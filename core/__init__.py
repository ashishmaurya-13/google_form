"""Core automation engine and persistence modules."""

from core.browser_manager import BrowserDiagnostics, BrowserManager
from core.database import DatabaseManager
from core.execution_engine import ExecutionEngine, ExecutionSummary
from core.field_mapper import (
    ExecutionPayload,
    FieldMapper,
    FieldMapping,
    RecordValidationResult,
)
from core.form_analyzer import FormAnalyzer, FormQuestion, FormSchema
from core.form_filler import FillResult, FormFiller
from core.spreadsheet_reader import SpreadsheetData, SpreadsheetReader

__all__ = [
    "BrowserDiagnostics",
    "BrowserManager",
    "DatabaseManager",
    "ExecutionEngine",
    "ExecutionPayload",
    "ExecutionSummary",
    "FieldMapper",
    "FieldMapping",
    "FillResult",
    "FormAnalyzer",
    "FormFiller",
    "FormQuestion",
    "FormSchema",
    "RecordValidationResult",
    "SpreadsheetData",
    "SpreadsheetReader",
]
