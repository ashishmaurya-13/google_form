# Smart Google Form Auto-Filler

A production-ready Python & Streamlit automation platform for inspecting Google Forms via Playwright, ingesting Excel/CSV/Google Sheets datasets, intelligently mapping columns to form questions, validating records by question type, and executing sequential batch submissions with persistent SQLite duplicate protection.

---

## Key Features

- **Real Google Form Intelligence Engine (`FormAnalyzer`)**
  - Extracts form title, description, sections, required flags, options, validation hints, and DOM `locator_metadata` via Playwright.
  - Supports 13 question types: `short_answer`, `paragraph`, `multiple_choice` (with `Other`), `checkboxes`, `dropdown`, `date`, `time`, `linear_scale`, `rating`, `multiple_choice_grid`, `checkbox_grid`, `file_upload`, and `unknown`.
  - Safely halts on CAPTCHA challenges, login walls, closed forms, and required-gated sections without bypassing protections.
- **Spreadsheet & Google Sheets Ingestion (`SpreadsheetReader`, `GoogleSheetsService`)**
  - Reads `.xlsx` (multi-worksheet selection via OpenPyXL), `.xls` (with optional `xlrd`), `.csv` (UTF-8/Latin-1 fallback), and Google Sheets URLs (public CSV export or authenticated Google Sheets API v4).
  - Detects headers, blank rows, duplicate rows, and column types while preserving leading zeros and phone numbers as strings.
- **Intelligent Field Mapping & Type-Aware Validation (`FieldMapper`)**
  - Multi-strategy 1-to-1 matching: exact, case-insensitive, label normalization, abbreviation expansion, synonym groups, semantic similarity + sample compatibility, and optional Gemini API tie-breaker.
  - Confidence tiers (`HIGH`, `MEDIUM`, `LOW`), ambiguity detection, manual override controls, unambiguous date/time normalization, and `READY` / `NEEDS_REVIEW` / `INVALID` / `SKIPPED` record classification.
- **Controlled Execution Engine & Persistent Duplicate Protection (`FormFiller`, `ExecutionEngine`)**
  - **Preview Mode** (fills and verifies fields in browser without clicking Submit) and **Real Submission Mode** (requires explicit user confirmation).
  - Sequential execution with configurable delay, retries on confirmed failures only, observable confirmation verification (`SUCCESS`, `FAILED`, `UNCERTAIN`, `NEEDS_REVIEW`), SHA-256 duplicate protection across restarts, and Pause/Resume/Stop controls.
  - Exportable CSV and JSON execution reports from **Execution History**.

---

## Architecture

```text
smart-google-form-autofiller/
├── app.py                        # Main Streamlit UI & 7-page navigation router
├── requirements.txt              # Python dependencies
├── .env.example                  # Safe environment variable template
├── config/
│   ├── constants.py              # App metadata, status enums, URL regexes
│   └── settings.py               # .env + SQLite-persisted Settings manager
├── core/
│   ├── browser_manager.py        # Playwright lifecycle, channel/executable resolution, diagnostics
│   ├── database.py               # SQLite persistence & non-destructive schema migrations
│   ├── form_analyzer.py          # Playwright Google Form inspection & FormSchema models
│   ├── spreadsheet_reader.py     # Excel/CSV/Google Sheets reader & data-integrity checks
│   ├── field_mapper.py           # Multi-strategy matcher, validator, and ExecutionPayload builder
│   ├── form_filler.py            # Playwright question filling, multi-section & confirmation verification
│   └── execution_engine.py       # Sequential batch runner, duplicate protection, pause/resume/stop
├── services/
│   ├── google_sheets.py          # Service Account API v4 + public CSV export reader
│   ├── validation.py             # Form/Sheet URL, file upload, and DataFrame validators
│   └── logger.py                 # Rotating file (`logs/app.log`) + console logging
├── components/
│   ├── sidebar.py                # 7-page navigation & live system status
│   ├── dashboard.py              # Persistent KPIs, system health, recent activity
│   ├── form_input.py             # Google Form URL input & validation
│   ├── spreadsheet_input.py      # Excel/CSV uploader & Google Sheets connector
│   ├── data_mapping.py           # 8-step mapping editor, record readiness & ExecutionPayload preview
│   ├── execution_panel.py        # Run Automation UI with Preview/Real mode & Pause/Resume/Stop
│   └── status_panel.py           # Badges, health cards, status panels
├── data/                         # SQLite DB & uploaded spreadsheets (gitignored)
├── logs/                         # Rotating logs & diagnostic screenshots (gitignored)
└── tests/                        # Unit, DB, UI, simulated, and real-browser E2E tests
```

---

## Technology Stack

- **Frontend:** Streamlit
- **Browser Automation:** Playwright (Chromium / Microsoft Edge channel fallback)
- **Data Processing:** Pandas, OpenPyXL
- **Google Sheets Integration:** `google-api-python-client`, `google-auth`, `requests` (public CSV export)
- **Persistence & Configuration:** SQLite (`sqlite3`), `python-dotenv`
- **Logging & Testing:** Python `logging` (`RotatingFileHandler`), `unittest` / `pytest`

---

## Requirements

- **Python:** 3.11+ (verified on Python 3.14)
- **OS:** Windows 10/11, macOS, or Linux
- **Browser:** Playwright Chromium (`playwright install chromium`) **or** an authorized Chromium-based browser such as Microsoft Edge (`PLAYWRIGHT_CHANNEL=auto` / `msedge`)

---

## Windows Setup & Installation (PowerShell)

```powershell
git clone https://github.com/ashishmaurya-13/google_form.git
cd google_form

# 1. Create and activate virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install Python dependencies (use `python -m pip` if `pip.exe` is restricted)
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 3. Install Playwright Chromium (optional if using authorized Microsoft Edge channel)
.\.venv\Scripts\python.exe -m playwright install chromium

# 4. Create local environment file (optional)
Copy-Item .env.example .env
```

> **Note on Windows Application Control:** If your organization's Windows Application Control policy blocks `ms-playwright` executables (`WinError 4551`), do **not** disable Windows security policies. Keep `PLAYWRIGHT_CHANNEL=auto` (or set `PLAYWRIGHT_CHANNEL=msedge` / `PLAYWRIGHT_EXECUTABLE_PATH=...` in `.env` or **Settings -> Browser & Execution**) to use an authorized system browser such as Microsoft Edge, or ask your IT administrator to allowlist the virtual environment's Playwright browser directory.

---

## Google Sheets & Optional Gemini Configuration

### Google Sheets Authentication
- **Public sheets** ("Anyone with the link can view") load automatically via CSV export without credentials.
- **Private sheets** require a Google Cloud Service Account JSON key:
  1. Enable **Google Sheets API** in Google Cloud Console.
  2. Create a Service Account and download its JSON key.
  3. Upload the key in **Settings -> Google Sheets API** (stored at `data/google_credentials.json`, gitignored) or set `GOOGLE_CREDENTIALS_PATH` in `.env`.
  4. Share the target spreadsheet with the Service Account's `client_email` (Viewer permission).

### Optional Gemini API Tie-Breaker
Set `GEMINI_API_KEY` in `.env` (or your environment) to enable optional Gemini assistance for ambiguous unmapped fields in **Data Mapping**. Core local matching operates completely offline without an API key.

---

## Launching the Application

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py
```

### Standard Execution Workflow

1. **New Automation:** Enter a Google Form URL and upload an `.xlsx`/`.csv` file (or connect a Google Sheet), then click **Save Automation**.
2. **Form Analysis:** Inspect the form's sections, question types, required constraints, and choice options via Playwright.
3. **Data Mapping:** Run **Auto Map Fields**, confirm or override any suggested columns, click **Save Mapping** & **Validate All Records**, and review `READY` / `NEEDS_REVIEW` / `INVALID` counts.
4. **Run Automation:**
   - First run **Preview / Test Mode** (verifies form filling without clicking Submit).
   - Switch to **Real Submission Mode**, check the explicit confirmation box, and click **Start Execution** (with Pause/Resume/Stop controls).
5. **Execution History:** Audit sessions, review or resolve `UNCERTAIN` submissions, and export CSV/JSON execution reports.

---

## Duplicate Protection & Security Safeguards

- **Deterministic Fingerprinting:** Each record submission is fingerprinted with SHA-256 across `(automation_id, form_url, source_reference, sheet_name, source_row, canonical_answers)` and stored in SQLite (`record_submissions`).
- **Duplicate Protection Limitation:** Google Forms does not provide a server-side idempotency key. If a click on Submit reaches Google's servers but confirmation times out locally, the record is marked **`UNCERTAIN`** and is **never** automatically retried—you must inspect your Google Form responses before resolving it manually.
- **No Security Bypass:** CAPTCHA challenges, Google Sign-In restrictions, and organization permission walls halt execution safely and capture a diagnostic screenshot without attempting bypasses.
- **Credential Privacy:** `.env` and `*credentials*.json` are gitignored, Gemini API keys are sent via HTTP headers (never logged in URLs), and form response contents are omitted from application logs.

---

## Running Tests

```powershell
.\.venv\Scripts\python.exe -m compileall -q .
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

---

## Troubleshooting & Known Limitations

- **`WinError 4551` / `spawn UNKNOWN` on Chromium:** Bundled Playwright Chromium is blocked by Windows Application Control on some locked-down hosts. Select `msedge` or `auto` in **Settings -> Browser & Execution -> Browser Channel**, or configure `PLAYWRIGHT_EXECUTABLE_PATH`.
- **Legacy `.xls` Files:** Reading `.xls` requires the optional `xlrd` package; `.xlsx` and `.csv` are supported out of the box.
- **File Upload Questions:** Google Forms file upload fields typically require Google sign-in and are flagged `NEEDS_REVIEW` by default rather than fabricating file paths.
- **Conditional Branching Forms:** Multi-section forms with required-field gates or answer-dependent branching stop safe inspection at the gated section (`partial` schema) unless all accessible sections can be traversed without inventing answers.
