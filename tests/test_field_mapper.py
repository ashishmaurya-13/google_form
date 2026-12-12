"""Comprehensive tests for intelligent field mapping, normalization, validation, and payload output."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from config.constants import (
    ConfidenceLevel,
    MappingStatus,
    RecordReadinessStatus,
)
from core.database import DatabaseManager
from core.field_mapper import ExecutionPayload, FieldMapper, FieldMapping
from core.form_analyzer import FormQuestion, FormSchema
from core.spreadsheet_reader import SpreadsheetReader


def _sample_form_schema() -> FormSchema:
    questions = [
        FormQuestion(question_id="q_name", title="Full Name", field_type="short_answer", required=True),
        FormQuestion(
            question_id="q_email",
            title="Email Address",
            field_type="short_answer",
            required=True,
            validation={"input_type": "email"},
        ),
        FormQuestion(question_id="q_phone", title="Mobile Number", field_type="short_answer", required=True),
        FormQuestion(question_id="q_college", title="College Name", field_type="short_answer", required=True),
        FormQuestion(
            question_id="q_dept",
            title="Department",
            field_type="dropdown",
            required=True,
            options=["CSE", "IT", "ECE"],
        ),
        FormQuestion(question_id="q_dob", title="Date of Birth", field_type="date", required=True),
        FormQuestion(
            question_id="q_tracks",
            title="Preferred Tracks",
            field_type="checkboxes",
            required=False,
            options=["AI & ML", "Cloud", "Security"],
        ),
        FormQuestion(
            question_id="q_rating",
            title="Satisfaction",
            field_type="linear_scale",
            required=False,
            options=["1", "2", "3", "4", "5"],
            validation={"min": 1, "max": 5},
        ),
        FormQuestion(
            question_id="q_slot",
            title="Preferred Time",
            field_type="time",
            required=False,
        ),
    ]
    return FormSchema(
        form_url="https://docs.google.com/forms/d/e/testform/viewform",
        form_title="Student Registration",
        questions=questions,
        total_sections=1,
    )


class TestFieldMapper(unittest.TestCase):
    """Verify multi-strategy matching, confidence tiers, type validation, DB storage, and ExecutionPayload."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp_dir.name)
        self.db = DatabaseManager(self.base / "mapping_test.db")
        self.reader = SpreadsheetReader(upload_dir=self.base / "uploads")
        self.mapper = FieldMapper()

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_label_normalization_and_exact_synonym_matching(self) -> None:
        self.assertEqual(self.mapper.normalize_label("fullName"), "full name")
        self.assertEqual(self.mapper.normalize_label("Email_Address:"), "email address")

        schema = _sample_form_schema()
        columns = [
            "Name",
            "Email",
            "Phone",
            "Institution",
            "Branch",
            "DOB",
            "Preferred Tracks",
            "Satisfaction",
            "Preferred Time",
            "Unrelated Notes XYZ",
        ]
        samples = {
            "Name": ["Aarav Sharma", "Priya Nair"],
            "Email": ["aarav@example.com"],
            "Phone": ["0987654321"],
            "Institution": ["IIT Madras"],
            "Branch": ["CSE"],
            "DOB": ["2002-05-14"],
            "Preferred Tracks": ["AI & ML; Cloud"],
            "Satisfaction": ["5"],
            "Preferred Time": ["2:30 PM"],
            "Unrelated Notes XYZ": ["misc"],
        }

        mappings = self.mapper.auto_map(
            columns=columns,
            questions=schema.questions,
            sample_values=samples,
            column_types={"Email": "email", "Phone": "phone", "DOB": "date"},
        )
        by_qid = {m.question_id: m for m in mappings}

        self.assertEqual(by_qid["q_name"].source_column, "Name")
        self.assertEqual(by_qid["q_email"].source_column, "Email")
        self.assertEqual(by_qid["q_phone"].source_column, "Phone")
        self.assertEqual(by_qid["q_college"].source_column, "Institution")
        self.assertEqual(by_qid["q_dept"].source_column, "Branch")
        self.assertEqual(by_qid["q_dob"].source_column, "DOB")
        self.assertEqual(by_qid["q_tracks"].source_column, "Preferred Tracks")
        self.assertEqual(by_qid["q_tracks"].confidence_level, ConfidenceLevel.HIGH.value)
        self.assertEqual(by_qid["q_tracks"].strategy, "exact")

        # Every assigned column is unique (1-to-1)
        assigned_cols = [m.source_column for m in mappings if m.source_column]
        self.assertEqual(len(assigned_cols), len(set(assigned_cols)))

    def test_ambiguous_matching_and_unrelated_columns_stay_unmapped(self) -> None:
        questions = [
            FormQuestion(question_id="q1", title="Contact Number", field_type="short_answer", required=True),
            FormQuestion(question_id="q2", title="Favorite Planet", field_type="short_answer", required=False),
        ]
        columns = ["Contact Phone", "Contact Mobile", "Invoice Total"]
        mappings = self.mapper.auto_map(columns=columns, questions=questions)
        by_qid = {m.question_id: m for m in mappings}

        self.assertTrue(by_qid["q1"].is_ambiguous)
        self.assertEqual(by_qid["q1"].confidence_level, ConfidenceLevel.MEDIUM.value)
        self.assertEqual(by_qid["q1"].status, MappingStatus.NEEDS_REVIEW.value)

        self.assertEqual(by_qid["q2"].source_column, "")
        self.assertEqual(by_qid["q2"].status, MappingStatus.UNMAPPED.value)

    def test_manual_mapping_and_optional_skip(self) -> None:
        questions = [
            FormQuestion(question_id="q_req", title="Full Name", field_type="short_answer", required=True),
            FormQuestion(question_id="q_opt", title="Bio", field_type="paragraph", required=False),
        ]
        mappings = self.mapper.auto_map(columns=["Applicant"], questions=questions)
        mappings = self.mapper.update_mapping(mappings, "q_req", "Applicant")
        mappings = self.mapper.update_mapping(mappings, "q_opt", "", skip_optional=True)

        summary = self.mapper.summarize_mappings(mappings)
        self.assertEqual(summary["mapped_questions"], 1)
        self.assertEqual(summary["skipped_optional"], 1)
        self.assertEqual(summary["required_missing"], 0)

    def test_type_aware_validation_normalization_and_multi_record_payload(self) -> None:
        schema = _sample_form_schema()
        csv_path = self.base / "students.csv"
        csv_lines = [
            "Name,Email,Phone,Institution,Branch,DOB,Preferred Tracks,Satisfaction,Preferred Time",
            # Row 2: READY (unambiguous date, email lowercased, leading zero phone preserved, 12h time normalized)
            "  Alice Smith ,ALICE@EXAMPLE.COM,0987654321,NIT Trichy,cse,15 Mar 2001,AI & ML; Cloud,5,2:30 PM",
            # Row 3: READY (unambiguous DD/MM/YYYY since 25 > 12)
            "Bob Ray,bob@example.com,+91 9876543210,IIT Delhi,it,25/04/2000,Security,4,14:15",
            # Row 4: NEEDS_REVIEW (ambiguous numeric date 03/04/2001 - never guessed)
            "Cara Lee,cara@example.com,0912345678,BITS Pilani,ECE,03/04/2001,Cloud,3,09:00",
            # Row 5: INVALID (bad email, invalid dropdown option, invalid calendar date, scale out of range)
            "Dan Poe,not-an-email,123,MIT,MECH,2001-02-30,Robotics,9,25:99",
            # Row 6: INVALID (missing required College Name and DOB)
            "Eva Kim,eva@example.com,0998877665,,CSE,,AI & ML,4,10:00 AM",
            # Rows 7-10: 4 more READY records to test batch scale
            "Fay Wu,fay@example.com,0900000001,Anna Univ,ECE,2002-01-10,AI & ML,5,11:00",
            "Gus Ho,gus@example.com,0900000002,VIT,IT,2002-02-11,Cloud,4,12:00",
            "Hana Li,hana@example.com,0900000003,SRM,CSE,2002-03-12,Security,5,13:00",
            "Ian Rex,ian@example.com,0900000004,IIIT,CSE,2002-04-13,AI & ML,4,14:00",
        ]
        csv_path.write_text("\n".join(csv_lines) + "\n", encoding="utf-8")

        sheet_data = self.reader.read_file(csv_path)
        self.assertEqual(sheet_data.row_count, 9)

        mappings = self.mapper.auto_map(
            columns=sheet_data.columns,
            questions=schema.questions,
            sample_values=sheet_data.sample_values_multi(),
            column_types=sheet_data.column_types,
        )

        # Persist automation + schema + mapping bundle + payload in SQLite
        auto_id = self.db.create_automation(
            name="Student Intake Batch",
            form_url=schema.form_url,
            form_title=schema.form_title,
            source_type=sheet_data.source_type,
            source_reference=sheet_data.source_reference,
            total_records=sheet_data.row_count,
            sheet_name=sheet_data.active_sheet,
            columns=sheet_data.columns,
            spreadsheet_metadata=sheet_data.metadata_summary(),
        )
        schema_id = self.db.save_form_schema(
            automation_id=auto_id,
            form_url=schema.form_url,
            form_title=schema.form_title,
            questions=[q.to_dict() for q in schema.questions],
            schema=schema.to_dict(),
        )

        payload = self.mapper.build_execution_payload(
            automation_id=auto_id,
            form_schema=schema,
            spreadsheet_data=sheet_data,
            mappings=mappings,
            form_schema_id=schema_id,
        )

        self.assertEqual(payload.summary["total_records"], 9)
        self.assertEqual(payload.summary["ready_records"], 6)
        self.assertEqual(payload.summary["needs_review_records"], 1)
        self.assertEqual(payload.summary["invalid_records"], 2)

        # Check normalization details on Row 2
        r2 = payload.records[0]
        self.assertEqual(r2["source_row"], 2)
        self.assertEqual(r2["status"], RecordReadinessStatus.READY.value)
        self.assertEqual(r2["answers"]["q_name"], "Alice Smith")
        self.assertEqual(r2["answers"]["q_email"], "alice@example.com")
        self.assertEqual(r2["answers"]["q_phone"], "0987654321")
        self.assertEqual(r2["answers"]["q_dept"], "CSE")
        self.assertEqual(r2["answers"]["q_dob"], "2001-03-15")
        self.assertEqual(r2["answers"]["q_tracks"], ["AI & ML", "Cloud"])
        self.assertEqual(r2["answers"]["q_slot"], "14:30")

        # Check Row 4 ambiguous date preserved without guessing
        r4 = payload.records[2]
        self.assertEqual(r4["status"], RecordReadinessStatus.NEEDS_REVIEW.value)
        self.assertEqual(r4["answers"]["q_dob"], "03/04/2001")

        # Check Row 5 & Row 6 errors
        r5 = payload.records[3]
        self.assertEqual(r5["status"], RecordReadinessStatus.INVALID.value)
        self.assertTrue(len(r5["errors"]) >= 4)

        r6 = payload.records[4]
        self.assertEqual(r6["status"], RecordReadinessStatus.INVALID.value)
        self.assertIn("College Name", r6["missing_required"])
        self.assertIn("Date of Birth", r6["missing_required"])

        # Verify SQLite persistence and ExecutionPayload round-trip
        self.db.save_field_mappings(
            automation_id=auto_id,
            mappings=[m.to_dict() for m in mappings],
            schema_id=schema_id,
            summary=payload.summary,
            validation_payload=payload.to_dict(),
        )
        bundle = self.db.get_mapping_bundle(auto_id)
        self.assertIsNotNone(bundle)
        assert bundle is not None
        self.assertEqual(bundle["schema_id"], schema_id)
        restored_payload = ExecutionPayload.from_dict(bundle["validation_payload"])
        self.assertEqual(len(restored_payload.records), 9)
        self.assertEqual(restored_payload.mappings[0]["column"], "Name")
        self.assertIsInstance(FieldMapping.from_dict(restored_payload.mappings[0]), FieldMapping)

    def test_grid_file_upload_and_unknown_validation(self) -> None:
        questions = [
            FormQuestion(
                question_id="q_mc_grid",
                title="Skill Matrix",
                field_type="multiple_choice_grid",
                required=True,
                validation={"rows": ["Python", "SQL"], "columns": ["Beginner", "Advanced"]},
            ),
            FormQuestion(
                question_id="q_cb_grid",
                title="Availability",
                field_type="checkbox_grid",
                required=False,
                validation={"rows": ["Mon", "Tue"], "columns": ["AM", "PM"]},
            ),
            FormQuestion(question_id="q_file", title="Resume", field_type="file_upload", required=False),
            FormQuestion(question_id="q_unk", title="Custom", field_type="unknown", required=False),
        ]
        mappings = [
            FieldMapping(source_column="Skills", question_id="q_mc_grid", question_title="Skill Matrix", field_type="multiple_choice_grid", required=True),
            FieldMapping(source_column="Avail", question_id="q_cb_grid", question_title="Availability", field_type="checkbox_grid", required=False),
            FieldMapping(source_column="ResumePath", question_id="q_file", question_title="Resume", field_type="file_upload", required=False),
            FieldMapping(source_column="CustomCol", question_id="q_unk", question_title="Custom", field_type="unknown", required=False),
        ]
        records = [
            {
                "source_row": 2,
                "values": {
                    "Skills": "Python=Advanced; SQL=Beginner",
                    "Avail": "Mon=AM|PM; Tue=AM",
                    "ResumePath": "cv.pdf",
                    "CustomCol": "val",
                },
            }
        ]
        results = self.mapper.validate_records(questions=questions, mappings=mappings, records=records)
        self.assertEqual(results[0].status, RecordReadinessStatus.NEEDS_REVIEW.value)
        self.assertEqual(results[0].answers["q_mc_grid"], {"Python": "Advanced", "SQL": "Beginner"})
        self.assertEqual(results[0].answers["q_cb_grid"], {"Mon": ["AM", "PM"], "Tue": ["AM"]})


if __name__ == "__main__":
    unittest.main()
