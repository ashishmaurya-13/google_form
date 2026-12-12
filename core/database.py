"""SQLite persistence layer for automations, schemas, mappings, logs, and settings."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from config.constants import (
    AutomationStatus,
    ExecutionSessionStatus,
    RecordStatus,
    SubmissionOutcome,
)
from config.settings import get_settings
from services.logger import get_logger

logger = get_logger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class DatabaseManager:
    """Thread-friendly SQLite database manager for Smart Google Form Auto-Filler."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        settings = get_settings()
        self.db_path = Path(db_path) if db_path else settings.database_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a SQLite connection with row factory and foreign keys enabled."""
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        """Create database tables and indexes idempotently."""
        with self.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS automations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    form_url TEXT NOT NULL,
                    form_title TEXT DEFAULT '',
                    source_type TEXT NOT NULL,
                    source_reference TEXT NOT NULL,
                    sheet_name TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'draft',
                    total_records INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    columns_json TEXT NOT NULL DEFAULT '[]',
                    spreadsheet_metadata_json TEXT NOT NULL DEFAULT '{}',
                    config_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS form_schemas (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    automation_id INTEGER,
                    form_url TEXT NOT NULL,
                    form_title TEXT DEFAULT '',
                    analysis_status TEXT NOT NULL DEFAULT 'completed',
                    total_sections INTEGER NOT NULL DEFAULT 1,
                    total_questions INTEGER NOT NULL DEFAULT 0,
                    questions_json TEXT NOT NULL DEFAULT '[]',
                    schema_json TEXT NOT NULL DEFAULT '{}',
                    inspected_at TEXT NOT NULL,
                    FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS field_mappings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    automation_id INTEGER NOT NULL,
                    schema_id INTEGER,
                    mappings_json TEXT NOT NULL DEFAULT '[]',
                    summary_json TEXT NOT NULL DEFAULT '{}',
                    validation_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS execution_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    automation_id INTEGER NOT NULL,
                    session_id INTEGER,
                    record_index INTEGER NOT NULL,
                    source_row INTEGER DEFAULT 0,
                    record_summary TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    error_category TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    confirmation_evidence TEXT DEFAULT '',
                    screenshot_path TEXT DEFAULT '',
                    duration_ms INTEGER DEFAULT 0,
                    executed_at TEXT NOT NULL,
                    FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS execution_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    automation_id INTEGER NOT NULL,
                    form_url TEXT NOT NULL,
                    source_reference TEXT NOT NULL DEFAULT '',
                    sheet_name TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL DEFAULT 'real',
                    status TEXT NOT NULL DEFAULT 'pending',
                    total_eligible INTEGER NOT NULL DEFAULT 0,
                    attempted_count INTEGER NOT NULL DEFAULT 0,
                    success_count INTEGER NOT NULL DEFAULT 0,
                    failed_count INTEGER NOT NULL DEFAULT 0,
                    uncertain_count INTEGER NOT NULL DEFAULT 0,
                    skipped_count INTEGER NOT NULL DEFAULT 0,
                    needs_review_count INTEGER NOT NULL DEFAULT 0,
                    current_record_index INTEGER NOT NULL DEFAULT 0,
                    current_source_row INTEGER NOT NULL DEFAULT 0,
                    pause_requested INTEGER NOT NULL DEFAULT 0,
                    stop_requested INTEGER NOT NULL DEFAULT 0,
                    config_json TEXT NOT NULL DEFAULT '{}',
                    error_summary TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS record_submissions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    automation_id INTEGER NOT NULL,
                    session_id INTEGER,
                    record_fingerprint TEXT NOT NULL,
                    source_row INTEGER NOT NULL,
                    record_index INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    error_category TEXT NOT NULL DEFAULT '',
                    error_message TEXT NOT NULL DEFAULT '',
                    confirmation_evidence TEXT NOT NULL DEFAULT '',
                    screenshot_path TEXT NOT NULL DEFAULT '',
                    resolved_by_user INTEGER NOT NULL DEFAULT 0,
                    resolution_note TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    completed_at TEXT NOT NULL,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE,
                    FOREIGN KEY (session_id) REFERENCES execution_sessions(id) ON DELETE SET NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_automations_status ON automations(status);
                CREATE INDEX IF NOT EXISTS idx_automations_created ON automations(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_execution_logs_auto ON execution_logs(automation_id);
                CREATE INDEX IF NOT EXISTS idx_form_schemas_url ON form_schemas(form_url);
                CREATE INDEX IF NOT EXISTS idx_exec_sessions_auto ON execution_sessions(automation_id, status);
                CREATE INDEX IF NOT EXISTS idx_rec_subs_fp ON record_submissions(automation_id, record_fingerprint);
                CREATE INDEX IF NOT EXISTS idx_rec_subs_status ON record_submissions(automation_id, status);
                """
            )
            self._migrate_form_schemas_table(conn)
            self._migrate_automations_and_mappings_tables(conn)
            self._migrate_execution_logs_table(conn)

    @staticmethod
    def _migrate_execution_logs_table(conn: sqlite3.Connection) -> None:
        """Add Prompt 4 execution telemetry columns non-destructively."""
        cols = {c["name"] for c in conn.execute("PRAGMA table_info(execution_logs)").fetchall()}
        additions = {
            "session_id": "INTEGER",
            "source_row": "INTEGER DEFAULT 0",
            "retry_count": "INTEGER DEFAULT 0",
            "error_category": "TEXT DEFAULT ''",
            "confirmation_evidence": "TEXT DEFAULT ''",
            "screenshot_path": "TEXT DEFAULT ''",
        }
        for col_name, col_def in additions.items():
            if col_name not in cols:
                conn.execute(f"ALTER TABLE execution_logs ADD COLUMN {col_name} {col_def}")

    @staticmethod
    def _migrate_automations_and_mappings_tables(conn: sqlite3.Connection) -> None:
        """Add Prompt 3 metadata and validation columns safely to existing DBs."""
        auto_cols = {c["name"] for c in conn.execute("PRAGMA table_info(automations)").fetchall()}
        if "spreadsheet_metadata_json" not in auto_cols:
            conn.execute(
                "ALTER TABLE automations ADD COLUMN spreadsheet_metadata_json TEXT NOT NULL DEFAULT '{}'"
            )

        map_cols = {c["name"] for c in conn.execute("PRAGMA table_info(field_mappings)").fetchall()}
        if "schema_id" not in map_cols:
            conn.execute("ALTER TABLE field_mappings ADD COLUMN schema_id INTEGER")
        if "summary_json" not in map_cols:
            conn.execute(
                "ALTER TABLE field_mappings ADD COLUMN summary_json TEXT NOT NULL DEFAULT '{}'"
            )
        if "validation_json" not in map_cols:
            conn.execute(
                "ALTER TABLE field_mappings ADD COLUMN validation_json TEXT NOT NULL DEFAULT '{}'"
            )

    @staticmethod
    def _migrate_form_schemas_table(conn: sqlite3.Connection) -> None:
        """Upgrade legacy Prompt 1 `form_schemas` table non-destructively."""
        cols = conn.execute("PRAGMA table_info(form_schemas)").fetchall()
        col_names = {c["name"] for c in cols}
        auto_id_notnull = any(c["name"] == "automation_id" and c["notnull"] == 1 for c in cols)
        if "schema_json" in col_names and not auto_id_notnull:
            return

        conn.execute("ALTER TABLE form_schemas RENAME TO _form_schemas_legacy")
        conn.execute(
            """
            CREATE TABLE form_schemas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                automation_id INTEGER,
                form_url TEXT NOT NULL,
                form_title TEXT DEFAULT '',
                analysis_status TEXT NOT NULL DEFAULT 'completed',
                total_sections INTEGER NOT NULL DEFAULT 1,
                total_questions INTEGER NOT NULL DEFAULT 0,
                questions_json TEXT NOT NULL DEFAULT '[]',
                schema_json TEXT NOT NULL DEFAULT '{}',
                inspected_at TEXT NOT NULL,
                FOREIGN KEY (automation_id) REFERENCES automations(id) ON DELETE CASCADE
            )
            """
        )
        conn.execute(
            """
            INSERT INTO form_schemas (id, automation_id, form_url, form_title, questions_json, inspected_at)
            SELECT id, automation_id, form_url, form_title, questions_json, inspected_at
            FROM _form_schemas_legacy
            """
        )
        conn.execute("DROP TABLE _form_schemas_legacy")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_form_schemas_url ON form_schemas(form_url)")

    # ------------------------------------------------------------------
    # Dashboard & Health Queries
    # ------------------------------------------------------------------
    def get_dashboard_stats(self) -> dict[str, Any]:
        """Aggregate persistent metrics for the main Dashboard."""
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_automations,
                    COALESCE(SUM(total_records), 0) AS total_records_queued,
                    COALESCE(SUM(success_count), 0) AS successful_submissions,
                    COALESCE(SUM(failed_count), 0) AS failed_submissions,
                    SUM(CASE WHEN status IN ('running', 'analyzing') THEN 1 ELSE 0 END) AS active_automations,
                    SUM(CASE WHEN status = 'draft' THEN 1 ELSE 0 END) AS draft_automations
                FROM automations
                """
            ).fetchone()

        total_automations = int(row["total_automations"] or 0)
        total_queued = int(row["total_records_queued"] or 0)
        successful = int(row["successful_submissions"] or 0)
        failed = int(row["failed_submissions"] or 0)
        processed = successful + failed
        success_rate = round((successful / processed) * 100.0, 1) if processed > 0 else 0.0

        return {
            "total_automations": total_automations,
            "total_records_queued": total_queued,
            "total_records_processed": processed,
            "successful_submissions": successful,
            "failed_submissions": failed,
            "success_rate": success_rate,
            "active_automations": int(row["active_automations"] or 0),
            "draft_automations": int(row["draft_automations"] or 0),
        }

    def check_health(self) -> dict[str, Any]:
        """Verify SQLite connectivity and return database diagnostics."""
        try:
            with self.connection() as conn:
                conn.execute("SELECT 1").fetchone()
            size_kb = round(self.db_path.stat().st_size / 1024, 1) if self.db_path.exists() else 0.0
            return {
                "healthy": True,
                "path": str(self.db_path),
                "size_kb": size_kb,
                "message": "SQLite connection healthy",
            }
        except sqlite3.Error as exc:
            logger.error("SQLite health check failed: %s", exc)
            return {
                "healthy": False,
                "path": str(self.db_path),
                "size_kb": 0.0,
                "message": str(exc),
            }

    # ------------------------------------------------------------------
    # Automations CRUD
    # ------------------------------------------------------------------
    def create_automation(
        self,
        name: str,
        form_url: str,
        source_type: str,
        source_reference: str,
        total_records: int = 0,
        sheet_name: str = "",
        form_title: str = "",
        columns: list[str] | None = None,
        spreadsheet_metadata: dict[str, Any] | None = None,
        config: dict[str, Any] | None = None,
        status: str = AutomationStatus.DRAFT.value,
    ) -> int:
        """Persist a new automation configuration and return its ID."""
        now = _utc_now_iso()
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO automations (
                    name, form_url, form_title, source_type, source_reference,
                    sheet_name, status, total_records, columns_json,
                    spreadsheet_metadata_json, config_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name.strip(),
                    form_url.strip(),
                    form_title.strip(),
                    source_type,
                    source_reference,
                    sheet_name,
                    status,
                    int(total_records),
                    json.dumps(columns or []),
                    json.dumps(spreadsheet_metadata or {}),
                    json.dumps(config or {}),
                    now,
                    now,
                ),
            )
            automation_id = int(cursor.lastrowid)
        logger.info("Created automation #%d (%s) with %d records.", automation_id, name, total_records)
        return automation_id

    def get_automation(self, automation_id: int) -> dict[str, Any] | None:
        """Fetch a single automation record by ID."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM automations WHERE id = ?",
                (int(automation_id),),
            ).fetchone()
        return self._row_to_automation(row) if row else None

    def list_automations(
        self,
        limit: int = 50,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """List saved automations ordered by most recently updated."""
        query = "SELECT * FROM automations"
        params: list[Any] = []
        if status and status != "all":
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(int(limit))

        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_automation(r) for r in rows]

    def update_automation(self, automation_id: int, **fields: Any) -> bool:
        """Update allowed fields on an automation record."""
        allowed = {
            "name",
            "form_url",
            "form_title",
            "source_type",
            "source_reference",
            "sheet_name",
            "status",
            "total_records",
            "success_count",
            "failed_count",
            "completed_at",
        }
        updates: list[str] = []
        params: list[Any] = []

        for key, value in fields.items():
            if key == "columns":
                updates.append("columns_json = ?")
                params.append(json.dumps(value))
            elif key == "spreadsheet_metadata":
                updates.append("spreadsheet_metadata_json = ?")
                params.append(json.dumps(value))
            elif key == "config":
                updates.append("config_json = ?")
                params.append(json.dumps(value))
            elif key in allowed:
                updates.append(f"{key} = ?")
                params.append(value)

        if not updates:
            return False

        updates.append("updated_at = ?")
        params.append(_utc_now_iso())
        params.append(int(automation_id))

        with self.connection() as conn:
            cursor = conn.execute(
                f"UPDATE automations SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            return cursor.rowcount > 0

    def delete_automation(self, automation_id: int) -> bool:
        """Delete an automation and cascade its schemas, mappings, and logs."""
        with self.connection() as conn:
            cursor = conn.execute(
                "DELETE FROM automations WHERE id = ?",
                (int(automation_id),),
            )
            deleted = cursor.rowcount > 0
        if deleted:
            logger.info("Deleted automation #%d.", automation_id)
        return deleted

    @staticmethod
    def _row_to_automation(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        try:
            item["columns"] = json.loads(item.pop("columns_json", "[]") or "[]")
        except json.JSONDecodeError:
            item["columns"] = []
        try:
            item["spreadsheet_metadata"] = json.loads(
                item.pop("spreadsheet_metadata_json", "{}") or "{}"
            )
        except json.JSONDecodeError:
            item["spreadsheet_metadata"] = {}
        try:
            item["config"] = json.loads(item.pop("config_json", "{}") or "{}")
        except json.JSONDecodeError:
            item["config"] = {}
        return item

    # ------------------------------------------------------------------
    # Schemas, Mappings, and Execution Logs
    # ------------------------------------------------------------------
    def save_form_schema(
        self,
        automation_id: int | None,
        form_url: str,
        form_title: str,
        questions: list[dict[str, Any]],
        schema: dict[str, Any] | None = None,
    ) -> int:
        """Store or replace inspected Google Form schema for an automation or standalone URL."""
        now = _utc_now_iso()
        schema_payload = dict(schema or {})
        analysis_status = str(schema_payload.get("analysis_status", "completed"))
        total_sections = int(schema_payload.get("total_sections", 1))
        total_questions = int(schema_payload.get("total_questions", len(questions)))

        with self.connection() as conn:
            if automation_id is not None:
                conn.execute(
                    "DELETE FROM form_schemas WHERE automation_id = ?",
                    (int(automation_id),),
                )
                conn.execute(
                    "UPDATE automations SET form_title = ?, updated_at = ? WHERE id = ?",
                    (form_title, now, int(automation_id)),
                )
            else:
                conn.execute(
                    "DELETE FROM form_schemas WHERE automation_id IS NULL AND form_url = ?",
                    (form_url.strip(),),
                )

            cursor = conn.execute(
                """
                INSERT INTO form_schemas (
                    automation_id, form_url, form_title, analysis_status,
                    total_sections, total_questions, questions_json, schema_json, inspected_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(automation_id) if automation_id is not None else None,
                    form_url.strip(),
                    form_title,
                    analysis_status,
                    total_sections,
                    total_questions,
                    json.dumps(questions),
                    json.dumps(schema_payload),
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def get_form_schema(self, automation_id: int) -> dict[str, Any] | None:
        """Retrieve saved form schema for an automation."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM form_schemas WHERE automation_id = ? ORDER BY id DESC LIMIT 1",
                (int(automation_id),),
            ).fetchone()
        return self._row_to_form_schema(row) if row else None

    def get_form_schema_by_url(self, form_url: str) -> dict[str, Any] | None:
        """Retrieve the most recently inspected schema matching `form_url`."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM form_schemas WHERE form_url = ? ORDER BY id DESC LIMIT 1",
                (form_url.strip(),),
            ).fetchone()
        return self._row_to_form_schema(row) if row else None

    def list_form_schemas(self, limit: int = 50) -> list[dict[str, Any]]:
        """List recently inspected Google Form schemas."""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM form_schemas ORDER BY inspected_at DESC, id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        return [self._row_to_form_schema(r) for r in rows]

    def delete_form_schema(
        self,
        automation_id: int | None = None,
        form_url: str | None = None,
    ) -> bool:
        """Delete stored form schema(s) by automation ID and/or form URL."""
        with self.connection() as conn:
            deleted = 0
            if automation_id is not None:
                cursor = conn.execute(
                    "DELETE FROM form_schemas WHERE automation_id = ?",
                    (int(automation_id),),
                )
                deleted += cursor.rowcount
            if form_url:
                cursor = conn.execute(
                    "DELETE FROM form_schemas WHERE form_url = ? AND automation_id IS NULL",
                    (form_url.strip(),),
                )
                deleted += cursor.rowcount
            return deleted > 0

    @staticmethod
    def _row_to_form_schema(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["questions"] = json.loads(data.pop("questions_json", "[]") or "[]")
        try:
            data["schema"] = json.loads(data.pop("schema_json", "{}") or "{}")
        except json.JSONDecodeError:
            data["schema"] = {}
        return data

    def save_field_mappings(
        self,
        automation_id: int,
        mappings: list[dict[str, Any]],
        schema_id: int | None = None,
        summary: dict[str, Any] | None = None,
        validation_payload: dict[str, Any] | None = None,
    ) -> int:
        """Store or replace column-to-question mappings and validation payload for an automation."""
        now = _utc_now_iso()
        with self.connection() as conn:
            conn.execute("DELETE FROM field_mappings WHERE automation_id = ?", (int(automation_id),))
            cursor = conn.execute(
                """
                INSERT INTO field_mappings (
                    automation_id, schema_id, mappings_json, summary_json, validation_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    int(automation_id),
                    int(schema_id) if schema_id is not None else None,
                    json.dumps(mappings),
                    json.dumps(summary or {}),
                    json.dumps(validation_payload or {}),
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def get_field_mappings(self, automation_id: int) -> list[dict[str, Any]]:
        """Retrieve saved field mappings for an automation."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT mappings_json FROM field_mappings WHERE automation_id = ? ORDER BY id DESC LIMIT 1",
                (int(automation_id),),
            ).fetchone()
        if not row:
            return []
        return json.loads(row["mappings_json"] or "[]")

    def get_mapping_bundle(self, automation_id: int) -> dict[str, Any] | None:
        """Retrieve full mapping bundle (mappings, summary stats, and execution payload)."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM field_mappings WHERE automation_id = ? ORDER BY id DESC LIMIT 1",
                (int(automation_id),),
            ).fetchone()
        if not row:
            return None
        data = dict(row)
        data["mappings"] = json.loads(data.pop("mappings_json", "[]") or "[]")
        try:
            data["summary"] = json.loads(data.pop("summary_json", "{}") or "{}")
        except json.JSONDecodeError:
            data["summary"] = {}
        try:
            data["validation_payload"] = json.loads(data.pop("validation_json", "{}") or "{}")
        except json.JSONDecodeError:
            data["validation_payload"] = {}
        return data

    def add_execution_log(
        self,
        automation_id: int,
        record_index: int,
        status: str = RecordStatus.PENDING.value,
        record_summary: str = "",
        error_message: str = "",
        duration_ms: int = 0,
        session_id: int | None = None,
        source_row: int = 0,
        retry_count: int = 0,
        error_category: str = "",
        confirmation_evidence: str = "",
        screenshot_path: str = "",
    ) -> int:
        """Insert a record-level execution log entry."""
        now = _utc_now_iso()
        with self.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO execution_logs (
                    automation_id, session_id, record_index, source_row, record_summary,
                    status, retry_count, error_category, error_message,
                    confirmation_evidence, screenshot_path, duration_ms, executed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(automation_id),
                    int(session_id) if session_id is not None else None,
                    int(record_index),
                    int(source_row),
                    record_summary,
                    status,
                    int(retry_count),
                    error_category,
                    error_message,
                    confirmation_evidence,
                    screenshot_path,
                    int(duration_ms),
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def get_execution_logs(
        self,
        automation_id: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Fetch execution logs, optionally filtered by automation ID."""
        if automation_id is not None:
            query = (
                "SELECT * FROM execution_logs WHERE automation_id = ? "
                "ORDER BY id DESC LIMIT ?"
            )
            params: tuple[Any, ...] = (int(automation_id), int(limit))
        else:
            query = "SELECT * FROM execution_logs ORDER BY id DESC LIMIT ?"
            params = (int(limit),)

        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Execution Sessions & Persistent Duplicate Protection (Prompt 4)
    # ------------------------------------------------------------------
    @staticmethod
    def compute_record_fingerprint(
        automation_id: int | str,
        form_url: str,
        source_reference: str,
        sheet_name: str,
        source_row: int,
        answers: dict[str, Any],
    ) -> str:
        """Compute deterministic SHA-256 identity for duplicate protection."""
        canonical = json.dumps(
            {
                "automation_id": str(automation_id),
                "form_url": form_url.strip(),
                "source_reference": source_reference.strip(),
                "sheet_name": sheet_name.strip(),
                "source_row": int(source_row),
                "answers": answers,
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def get_active_execution_session(self, automation_id: int) -> dict[str, Any] | None:
        """Return currently running execution session for an automation, if any."""
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM execution_sessions
                WHERE automation_id = ? AND status = ?
                ORDER BY id DESC LIMIT 1
                """,
                (int(automation_id), ExecutionSessionStatus.RUNNING.value),
            ).fetchone()
        return self._row_to_session(row) if row else None

    def create_execution_session(
        self,
        automation_id: int,
        form_url: str,
        source_reference: str = "",
        sheet_name: str = "",
        mode: str = "real",
        total_eligible: int = 0,
        config: dict[str, Any] | None = None,
        status: str = ExecutionSessionStatus.RUNNING.value,
    ) -> int:
        """Create a new execution session, guarding against concurrent running sessions."""
        now = _utc_now_iso()
        with self.connection() as conn:
            active = conn.execute(
                "SELECT id FROM execution_sessions WHERE automation_id = ? AND status = ?",
                (int(automation_id), ExecutionSessionStatus.RUNNING.value),
            ).fetchone()
            if active is not None:
                raise RuntimeError(
                    f"Automation #{automation_id} already has an active running execution session (#{active['id']})."
                )

            cursor = conn.execute(
                """
                INSERT INTO execution_sessions (
                    automation_id, form_url, source_reference, sheet_name, mode,
                    status, total_eligible, config_json, started_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(automation_id),
                    form_url.strip(),
                    source_reference,
                    sheet_name,
                    mode,
                    status,
                    int(total_eligible),
                    json.dumps(config or {}),
                    now,
                    now,
                ),
            )
            return int(cursor.lastrowid)

    def get_execution_session(self, session_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            row = conn.execute(
                "SELECT * FROM execution_sessions WHERE id = ?",
                (int(session_id),),
            ).fetchone()
        return self._row_to_session(row) if row else None

    def get_latest_execution_session(
        self,
        automation_id: int,
        mode: str | None = None,
    ) -> dict[str, Any] | None:
        query = "SELECT * FROM execution_sessions WHERE automation_id = ?"
        params: list[Any] = [int(automation_id)]
        if mode:
            query += " AND mode = ?"
            params.append(mode)
        query += " ORDER BY id DESC LIMIT 1"
        with self.connection() as conn:
            row = conn.execute(query, params).fetchone()
        return self._row_to_session(row) if row else None

    def list_execution_sessions(
        self,
        automation_id: int | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        if automation_id is not None:
            query = "SELECT * FROM execution_sessions WHERE automation_id = ? ORDER BY id DESC LIMIT ?"
            params: tuple[Any, ...] = (int(automation_id), int(limit))
        else:
            query = "SELECT * FROM execution_sessions ORDER BY id DESC LIMIT ?"
            params = (int(limit),)
        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_session(r) for r in rows]

    def update_execution_session(self, session_id: int, **fields: Any) -> bool:
        allowed = {
            "status",
            "total_eligible",
            "attempted_count",
            "success_count",
            "failed_count",
            "uncertain_count",
            "skipped_count",
            "needs_review_count",
            "current_record_index",
            "current_source_row",
            "pause_requested",
            "stop_requested",
            "error_summary",
            "completed_at",
        }
        updates: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key == "config":
                updates.append("config_json = ?")
                params.append(json.dumps(value))
            elif key in allowed:
                updates.append(f"{key} = ?")
                params.append(value)

        if not updates:
            return False
        updates.append("updated_at = ?")
        params.append(_utc_now_iso())
        params.append(int(session_id))
        with self.connection() as conn:
            cursor = conn.execute(
                f"UPDATE execution_sessions SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            return cursor.rowcount > 0

    def request_session_pause(self, session_id: int) -> bool:
        return self.update_execution_session(session_id, pause_requested=1)

    def request_session_stop(self, session_id: int) -> bool:
        return self.update_execution_session(session_id, stop_requested=1)

    def clear_session_control_flags(self, session_id: int) -> bool:
        return self.update_execution_session(session_id, pause_requested=0, stop_requested=0)

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        try:
            item["config"] = json.loads(item.pop("config_json", "{}") or "{}")
        except json.JSONDecodeError:
            item["config"] = {}
        item["pause_requested"] = bool(item.get("pause_requested", 0))
        item["stop_requested"] = bool(item.get("stop_requested", 0))
        return item

    def upsert_record_submission(
        self,
        automation_id: int,
        session_id: int | None,
        record_fingerprint: str,
        source_row: int,
        record_index: int,
        status: str,
        retry_count: int = 0,
        error_category: str = "",
        error_message: str = "",
        confirmation_evidence: str = "",
        screenshot_path: str = "",
        started_at: str | None = None,
        completed_at: str | None = None,
        duration_ms: int = 0,
        resolved_by_user: int = 0,
        resolution_note: str = "",
    ) -> int:
        """Persist or update per-record submission status transactionally."""
        now = _utc_now_iso()
        start_ts = started_at or now
        end_ts = completed_at or now
        with self.connection() as conn:
            existing = conn.execute(
                """
                SELECT id FROM record_submissions
                WHERE automation_id = ? AND record_fingerprint = ?
                ORDER BY id DESC LIMIT 1
                """,
                (int(automation_id), record_fingerprint),
            ).fetchone()

            if existing is not None:
                rec_id = int(existing["id"])
                conn.execute(
                    """
                    UPDATE record_submissions SET
                        session_id = ?, source_row = ?, record_index = ?, status = ?,
                        retry_count = ?, error_category = ?, error_message = ?,
                        confirmation_evidence = ?, screenshot_path = ?,
                        resolved_by_user = ?, resolution_note = ?,
                        started_at = ?, completed_at = ?, duration_ms = ?
                    WHERE id = ?
                    """,
                    (
                        int(session_id) if session_id is not None else None,
                        int(source_row),
                        int(record_index),
                        status,
                        int(retry_count),
                        error_category,
                        error_message,
                        confirmation_evidence,
                        screenshot_path,
                        int(resolved_by_user),
                        resolution_note,
                        start_ts,
                        end_ts,
                        int(duration_ms),
                        rec_id,
                    ),
                )
                return rec_id

            cursor = conn.execute(
                """
                INSERT INTO record_submissions (
                    automation_id, session_id, record_fingerprint, source_row, record_index,
                    status, retry_count, error_category, error_message,
                    confirmation_evidence, screenshot_path, resolved_by_user, resolution_note,
                    started_at, completed_at, duration_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(automation_id),
                    int(session_id) if session_id is not None else None,
                    record_fingerprint,
                    int(source_row),
                    int(record_index),
                    status,
                    int(retry_count),
                    error_category,
                    error_message,
                    confirmation_evidence,
                    screenshot_path,
                    int(resolved_by_user),
                    resolution_note,
                    start_ts,
                    end_ts,
                    int(duration_ms),
                ),
            )
            return int(cursor.lastrowid)

    def is_record_protected(
        self,
        automation_id: int,
        record_fingerprint: str,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """Check whether duplicate protection blocks submitting this record again."""
        with self.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM record_submissions
                WHERE automation_id = ? AND record_fingerprint = ?
                ORDER BY id DESC LIMIT 1
                """,
                (int(automation_id), record_fingerprint),
            ).fetchone()
        if not row:
            return False, "", None

        rec = dict(row)
        status = rec.get("status", "")
        if status == SubmissionOutcome.SUCCESS.value:
            return True, "duplicate_success", rec
        if status == SubmissionOutcome.UNCERTAIN.value and not bool(rec.get("resolved_by_user", 0)):
            return True, "unresolved_uncertain", rec
        return False, "", rec

    def resolve_uncertain_record(
        self,
        submission_id: int,
        new_status: str,
        note: str = "",
    ) -> bool:
        """Explicit user review decision for an UNCERTAIN submission."""
        if new_status not in {
            SubmissionOutcome.SUCCESS.value,
            SubmissionOutcome.FAILED.value,
            SubmissionOutcome.SKIPPED.value,
        }:
            raise ValueError(f"Invalid resolution status: {new_status}")

        with self.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE record_submissions
                SET status = ?, resolved_by_user = 1, resolution_note = ?, completed_at = ?
                WHERE id = ?
                """,
                (new_status, note.strip(), _utc_now_iso(), int(submission_id)),
            )
            return cursor.rowcount > 0

    def get_record_submissions(
        self,
        automation_id: int,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM record_submissions WHERE automation_id = ?"
        params: list[Any] = [int(automation_id)]
        if status and status != "ALL":
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY source_row ASC, id DESC"
        with self.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------
    # Persistent App Settings
    # ------------------------------------------------------------------
    def set_setting(self, key: str, value: Any) -> None:
        """Persist a single application setting."""
        now = _utc_now_iso()
        serialized = json.dumps(value)
        with self.connection() as conn:
            conn.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, serialized, now),
            )

    def set_many_settings(self, settings_dict: dict[str, Any]) -> None:
        """Persist multiple settings atomically."""
        now = _utc_now_iso()
        with self.connection() as conn:
            for key, value in settings_dict.items():
                conn.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), now),
                )

    def get_setting(self, key: str, default: Any = None) -> Any:
        """Read a persisted application setting."""
        with self.connection() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?",
                (key,),
            ).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except json.JSONDecodeError:
            return row["value"]

    def get_all_settings(self) -> dict[str, Any]:
        """Return all persisted settings as a dictionary."""
        with self.connection() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
        result: dict[str, Any] = {}
        for row in rows:
            try:
                result[row["key"]] = json.loads(row["value"])
            except json.JSONDecodeError:
                result[row["key"]] = row["value"]
        return result
