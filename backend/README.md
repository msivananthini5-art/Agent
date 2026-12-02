# LicenseIQ database

The backend uses SQLAlchemy with SQLite. On FastAPI startup, `init_db()` creates
the schema in `backend/data/licenseiq.db` (or the SQLite path configured by
`DATABASE_URL`). Schema changes to existing tables require a migration; startup
applies explicit, idempotent migrations that preserve existing records.

Use `get_db()` for request-scoped sessions. For standalone operations,
`session_scope()` commits on success and rolls back before re-raising errors.
Dates use Python `date` values; timestamps are stored and returned in UTC.
SMTP credentials must remain in environment variables and are rejected as
application-setting keys.

## Excel upload

`POST /api/licenses/upload` accepts a multipart `file` field containing an
`.xlsx` workbook and processes all worksheets with recognizable identity
headers. Header aliases include Employee Number/Emp ID, Full Name, Dept,
Product, Valid From, Expiry Date, and Subscription ID. Employee ID plus
License Key (or License Name when no key column exists) identifies a record.
Existing records can be updated from partial sheets; new records require
employee name, license name, start date, and end date. Blank uploaded cells do
not erase stored values. Additional columns and recognized source aliases are
preserved in dynamic fields. Dates must be native Excel dates or ISO extended
date-only `YYYY-MM-DD` text. Blank rows are ignored; duplicate rows are
reported and not overwritten. Native Excel
datetime cells are accepted with their time portion discarded. Excel does not
store timezone information, and timezone-bearing date strings or timestamps
are not supported. Numeric Excel serials are accepted only when the cell
format identifies the value as a date; unformatted numeric values are rejected.
The upload is
limited to 10 MiB compressed, 50 MiB expanded, and 50,000 worksheet rows.
The first 256 columns are read.
`valid_rows` includes duplicates; `inserted_rows` excludes them. The response
includes `duplicate_rows`, `invalid_rows`, and `skipped_rows`. `total_rows`
includes blank rows within the worksheet's read range, and the outcome counts
(`inserted_rows`, `duplicate_rows`, `invalid_rows`, and `skipped_rows`) sum to
`total_rows`.

Example:

```powershell
curl.exe -F "file=@licenses.xlsx" http://localhost:8000/api/licenses/upload
```

The response includes the row counts and a `row_errors` list for invalid and
duplicate records. The additive `skipped_rows` count reports wholly blank rows;
these do not have `row_errors` entries. File-level problems such as missing
headers return an HTTP error with a `detail` message.

Run the database tests from `backend`:

```powershell
.\venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Phase 3 license monitoring

`app.agent.license_agent.run_license_agent()` reads active licenses from SQLite,
calculates the 30-calendar-day alert date, determines the deterministic status
using today's date in `Asia/Kolkata`, and creates or updates the matching
`AlertHistory` cycle. It returns structured results for each active license.
The function accepts an optional SQLAlchemy session and `today_provider`
callable for deterministic tests. When a session is supplied, the caller owns
its transaction and must commit it. A sent history record is preserved, and a
renewed `end_date` creates a separate cycle. This phase does not send email or
start a scheduler.

Run all backend tests from `backend`:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m pytest tests -q
```

## Phase 4 advisory AI analysis

The AI analysis endpoint is advisory only. Python computes the alert date and
status; AI output cannot change license records, alert history, recipients, or
actions. The request sends only the license name, Python-computed status and
dates, and the deterministic status explanation. License keys and employee
details are not sent.

Install Ollama, then download the configured model:

```powershell
ollama pull qwen3:1.7b
```

Start the Ollama service in a separate terminal (if it is not already running):

```powershell
ollama serve
```

Set these values in `backend/.env`:

```dotenv
AI_PROVIDER=ollama
AI_ENABLED=true
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen3:1.7b
AI_TIMEOUT_SECONDS=120
```

Start the backend from `backend`:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Request an analysis for an existing license:

```powershell
curl.exe -X POST http://localhost:8000/api/ai/analyze/1
```

Only validated JSON is persisted in the existing `ai_analysis` table. Ollama
unavailability, timeouts, invalid model output, and configuration failures
return controlled errors without storing a successful analysis. These tests
mock the Ollama HTTP response and do not require a running model.

## Phase 5 agent orchestration

`app.agent.orchestrator.run_orchestrator()` runs the existing monitor, date,
decision, and alert-history processing before requesting optional advisory
analysis from the Phase 4 reasoning agent. Python status results are retained
when Ollama fails. A per-license deterministic failure is isolated with a
savepoint; its result has a null status and an error marker, while other
licenses continue. The run records aggregate execution events in the existing
`agent_events` table. Callers may provide a SQLAlchemy session and
`today_provider`; as with Phase 3, the caller owns and must commit the supplied
session. Without a supplied session, deterministic history is committed by the
orchestrator before advisory AI calls.

Run the orchestration tests from `backend`:

```powershell
.\.venv\Scripts\python.exe -m unittest tests.test_orchestrator -v
.\.venv\Scripts\python.exe -m pytest tests\test_orchestrator.py -q
```

## Phase 6 dashboard and agent APIs

The read-only `GET /api/licenses` endpoint returns a paginated list and accepts
`page`, `page_size` (maximum 100), and optional `active` query parameters.
`GET /api/licenses/{license_id}` returns one license. License keys are not
included in either response. Active-license dates and statuses are calculated
with the existing deterministic decision agent; inactive licenses have null
status and alert date.

`GET /api/dashboard` returns total and active license counts plus the four
deterministic status counts. Status counts include active licenses only.
`GET /api/history` returns paginated alert cycles without license keys or
stored error details. `GET /api/agent/status` reports each agent's enabled
configuration and latest recorded event; its enabled flag does not probe
Ollama availability. `POST /api/agent/run` manually runs the existing
orchestrator and persists deterministic history and agent events.

Start the backend from `backend`:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Run the backend tests from `backend`:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m pytest tests -q
```

## Email notifications and daily scheduler

The notification service reuses the existing `alert_history` and
`agent_events` tables. It sends only when an active license's deterministic
alert date equals today's date in `APP_TIMEZONE`; late alerts are skipped.
All due licenses are sent together in one PM-only email. Each expiry cycle is
identified by employee ID, normalized license name, and expiry date. The
database records `PENDING` before SMTP submission and changes every claimed
cycle to `SENT` only after SMTP accepts the consolidated message. `FAILED`,
`PENDING`, and already-sent cycles are not automatically retried; a renewed
expiry date creates a new cycle. Startup safely upgrades the existing alert
history table while preserving its rows.

Configure these values in `backend/.env` or the process environment. Keep
`EMAIL_ENABLED=false` unless email delivery is intentionally approved. SMTP
credentials are read only from the environment and are never stored in
SQLite. For Gmail, use an app password for `SMTP_PASSWORD`.

```dotenv
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=
SMTP_PASSWORD=
EMAIL_FROM=
PROJECT_MANAGER_EMAIL= # PM_EMAIL is also accepted
EMAIL_ENABLED=true
TIMEZONE=Asia/Kolkata
ALERT_DAYS=30
SCHEDULE_HOUR=9
SCHEDULE_MINUTE=0
```

`SMTP_USER` is accepted as an alias for `SMTP_USERNAME`. Port 587 uses
STARTTLS; port 465 uses implicit SSL. The authenticated test-email endpoint is
separate from automated alerts and remains available while
automated sending is disabled. It does not read or modify licenses or alert history;
HTTP 200 means the SMTP server accepted the message for delivery. SMTP
authentication and delivery failures are reported without exposing secrets.
The Agent Monitor displays the masked recipient, configuration status, last
email status, and a **Test Email** button.

`TIMEZONE` is canonical; `APP_TIMEZONE` remains a backwards-compatible alias.
`ALERT_DAYS`, `SCHEDULE_HOUR`, and `SCHEDULE_MINUTE` are parsed and used by
date calculation and the daily APScheduler trigger. Configuration is loaded
when the backend process starts, so restart the backend after changes.
`EMAIL_ENABLED=true` enables real PM-only automated delivery on due dates; use
`false` to keep automated SMTP disabled during development or verification.

After starting the backend, use the app's authenticated Agent Monitor or send
the request from PowerShell with the same API token used at sign-in:

```powershell
curl.exe -X POST `
  -H "Authorization: Bearer $env:LICENSEIQ_API_TOKEN" `
  http://127.0.0.1:8000/api/agent/test-email
```

The FastAPI lifespan starts one APScheduler instance per application process,
registers one daily job using `SCHEDULE_HOUR`, `SCHEDULE_MINUTE`, and `TIMEZONE`,
and stops it during shutdown. A startup before the configured time waits for
the scheduled job. A startup after the configured time may
run one catch-up for the current calendar day only if no run has started today;
prior-day alerts are never sent. The database alert-cycle claim prevents
duplicates. When email is disabled, the scheduler still records license counts
but makes no SMTP connection. Scheduler startup, execution, catch-up, and
shutdown are recorded in `agent_events`.

`GET /api/agents/scheduler-status` reports the actual in-process scheduler
state, next run, last completed execution, and execution counts. Skipped
duplicate startup attempts have an explicit reason and do not replace the
metrics from the last actual run. `GET /api/agent/diagnostics` reports the
resolved SQLite path, record counts, date/time configuration, masked recipient,
SMTP readiness, and latest skip reason. `POST /api/agent/diagnostics/run`
classifies the current SQLite records without writing alert history or sending
email; the Agent Monitor exposes this as **Run Diagnostic Now**. The older
`POST /api/agents/preview` remains read-only. Use `POST /api/agent/test-email`
for a separate manually requested SMTP test. Automated tests mock SMTP and do
not send real messages.

The single-scheduler guarantee is process-local. Run the application with one
Uvicorn worker; the database claim also prevents duplicate delivery if two
workers race for the same alert cycle.

## Phase 7 React dashboard integration

The canonical React/Vite application is the top-level `frontend` directory.
The backend exposes these dashboard routes while retaining the earlier paths
for compatibility:

- `GET /api/dashboard/summary` returns database-backed license counts.
- `GET /api/licenses` supports `page`, `page_size`, `search`, `status`, and
  `active` filters. Status filtering uses the deterministic date agent.
- `GET /api/licenses/{license_id}` returns license details without its key.
- `PUT /api/licenses/{license_id}` accepts only an `end_date`. A renewal keeps
  prior alert history and records a separate cycle for the changed expiry date;
  it does not send email.
- `POST /api/licenses/upload` reuses the existing workbook validation/import
  service and does not send email.
- `GET /api/agents/status`, `GET /api/agents/events`, and
  `POST /api/agents/run` expose agent state, paginated events, and manual
  orchestration. The manual run does not send email.
- `GET /api/agent/email-status` reports masked recipient and the latest
  delivery attempt. `POST /api/agent/test-email` sends a separate, manually
  requested test only to the configured Project Manager.
- `GET /api/alerts/history` returns paginated alert cycles without license keys
  or stored error details.

CORS allows `http://localhost:5173` and `http://127.0.0.1:5173` by default.
Set `FRONTEND_ORIGINS` to a comma-separated list when using another local
development origin. The frontend reads the optional `VITE_API_BASE_URL`;
without it, requests go to `http://localhost:8000`.

Run the backend from `backend`:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

In another terminal, run the canonical frontend from the project root:

```powershell
Set-Location C:\indium\LicenseIQ\frontend
npm run dev -- --host 127.0.0.1
```

The UI displays real API data, validation outcomes, agent events, and advisory
AI analysis. Python remains authoritative for dates and statuses; dashboard
reads and AI analysis do not send email. Keep `EMAIL_ENABLED=false` unless
delivery is explicitly configured and approved.

## Phase 8 security, testing, and deployment

### Installation

Install Python 3.12 and Node.js/npm supported by the installed Vite version.
From the project root:

```powershell
Set-Location C:\indium\LicenseIQ\backend
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Set-Location C:\indium\LicenseIQ\frontend
npm install
```

### Environment and access

Create `backend/.env` from the settings below and keep it outside source
control. The root `.gitignore` excludes `.env` files, SQLite databases, virtual
environments, and frontend build output. If a secret-bearing file was already
committed in another checkout, an ignore rule does not remove it from history;
rotate those credentials and remove the tracked copy through the repository's
approved source-control process.

LicenseIQ requires a bearer token for API access. Generate a high-entropy token
locally and place it only in `backend/.env`; enter the same token in the
frontend sign-in screen. The frontend keeps it in memory only and does not
embed it in the JavaScript bundle or browser storage.

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configure:

```dotenv
DATABASE_URL=sqlite:///data/licenseiq.db
FRONTEND_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
LICENSEIQ_API_TOKEN=<paste-the-generated-token-here>

AI_PROVIDER=ollama
AI_ENABLED=true
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen3:1.7b
AI_TIMEOUT_SECONDS=120

SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USERNAME=
SMTP_PASSWORD=
EMAIL_FROM=
PROJECT_MANAGER_EMAIL=
EMAIL_ENABLED=false
APP_TIMEZONE=Asia/Kolkata
```

The backend fails closed with `503` if the token is missing or shorter than 32
ASCII characters. Protected routes—including dashboard reads, uploads,
renewals, AI analysis, and agent execution—require a matching bearer token.
Do not expose the backend publicly; keep it bound to localhost for local
development.

### Database initialization

At startup, `init_db()` creates missing SQLAlchemy tables in the configured
SQLite database, adds dynamic Excel-field storage to legacy license tables,
adds the agent execution call-status column to legacy history, upgrades legacy
alert-cycle history while preserving existing rows, and backfills the employee
directory from existing license records. These are additive schema changes;
startup stops if an existing alert history contains duplicate cycles that
cannot be migrated safely. Back up the database before upgrading. The default
database is `backend/data/licenseiq.db`; set `DATABASE_URL` to a different
SQLite path to relocate it.

### Ollama

Install and start Ollama on a trusted local interface, then download the model:

```powershell
ollama pull qwen3:1.7b
ollama serve
```

The advisory analysis endpoint sends the license name and Python-computed
status/date facts; its response cannot change database records or deterministic
eligibility. The employee agent also sends the user's request and declared tool
schemas to Ollama. For Excel requests, only worksheet names and headers are
provided for tool selection; workbook row values stay in the deterministic
import service. Forecast summaries receive known expiry counts, and email-copy
generation receives verified DUE TODAY record facts. The email's factual rows
and recipient are rendered and checked by Python. Keep Ollama reachable only
from trusted hosts and configure it as a trusted data processor.

### Backend and frontend startup

Start one backend worker from `backend` (do not use `--reload` in production):

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

For local development only, add `--reload`. Build the canonical frontend from
`frontend`:

```powershell
Set-Location C:\indium\LicenseIQ\frontend
npm run build
```

For local development, start Vite separately:

```powershell
npm run dev -- --host 127.0.0.1
```

Set `VITE_API_BASE_URL` at frontend build time if the API is not at
`http://localhost:8000`. Configure `FRONTEND_ORIGINS` to exact trusted origins;
do not use wildcard origins. CORS is not an authentication mechanism. In
production, serve the generated `frontend/dist` as static files from the HTTPS
reverse proxy and proxy `/api` requests to the private Uvicorn listener; do not
expose Vite's development server.

### Scheduler operation

FastAPI lifespan starts and stops the APScheduler job. It runs daily at 09:00
in `APP_TIMEZONE` (default `Asia/Kolkata`). Startup catch-up considers only
cycles whose alert date is today. It does not send late alerts. The server
process must remain running for the daily job to execute; schedule downtime
monitoring and controlled restarts. Run exactly one Uvicorn worker because the
scheduler singleton is process-local. Database cycle claiming prevents a
concurrent duplicate send; `SENT` and `FAILED` cycles are terminal and failed
delivery is not automatically retried.

Keep `EMAIL_ENABLED=false` by default. Automated tests mock SMTP and do not send
real messages. Before intentionally enabling delivery, validate Gmail app
passwords, the Project Manager address, TLS, and the approval process.

### Backup and restore

Use SQLite's online backup API to create a consistent snapshot while the
application is running:

```powershell
Set-Location C:\indium\LicenseIQ\backend
New-Item -ItemType Directory -Force backups | Out-Null
.\.venv\Scripts\python.exe -c "import sqlite3; source=sqlite3.connect('data/licenseiq.db'); target=sqlite3.connect('backups/licenseiq-backup.db'); source.backup(target); target.close(); source.close()"
```

Store encrypted backups outside the application host with restricted access
and a defined retention policy. Periodically test restores on a separate copy.
To restore, stop the backend, preserve the current database, copy the selected
backup to the configured database path, verify the restored application, and
then restart the backend. Do not overwrite the only backup or restore into a
live database. For the default database path, the copy commands are:

```powershell
Set-Location C:\indium\LicenseIQ\backend
Copy-Item -LiteralPath .\data\licenseiq.db -Destination .\backups\before-restore.db
Copy-Item -LiteralPath .\backups\licenseiq-backup.db -Destination .\data\licenseiq.db
```

### Production deployment and security

- Terminate HTTPS at a maintained reverse proxy/load balancer; do not expose
  the development Vite server or plain-HTTP Uvicorn publicly.
- Bind Uvicorn to loopback or a private network behind the proxy. Use one worker
  for the in-process scheduler, a process supervisor, health monitoring, and
  controlled restarts.
- Set exact production `FRONTEND_ORIGINS`; keep frontend and API on HTTPS.
- Keep the backend bound to loopback/private networking and protect the
  `LICENSEIQ_API_TOKEN` environment value. Never put tokens or SMTP credentials
  in frontend build variables, logs, or source control.
- The single shared API token grants access to all protected operations; it
  does not provide per-user roles or audit identities. Use an identity-aware
  gateway before any broader deployment.
- Keep email disabled unless approved. When enabled, only the configured
  Project Manager is a recipient; no employee, CC, or BCC recipients are used.
- SQLite is suitable for a small single-host deployment. For high write
  concurrency or multi-host scaling, plan a database migration and scheduler
  leader election before scaling out.
- Add deployment-specific rate limits, security headers/CSP, and centralized
  monitoring before exposing this application to untrusted networks.

### Troubleshooting

- `401`: enter the configured API token on the login screen.
- `503` on API requests: set `LICENSEIQ_API_TOKEN` to a high-entropy secret of
  at least 32 ASCII characters in `backend/.env`, then restart the backend.
- Browser CORS error: match the browser's exact scheme/host/port in
  `FRONTEND_ORIGINS`, then restart the backend.
- `404` for a new API path: restart an old backend process so it loads the
  current router registrations.
- Ollama unavailable: confirm `ollama serve`, the configured base URL, and
  model availability; deterministic statuses remain authoritative.
- Upload rejected: use a valid `.xlsx` file within size/row limits with all six
  required headers and supported date formats.
- Scheduler not running: confirm the FastAPI process is live, check startup
  events, and use one worker. A stopped server cannot run the daily job.
- Database busy: keep one application worker, avoid copying the live SQLite
  file directly, and use the online backup API.

### Employee management

Employee directory operations use the same SQLite-backed service whether
called manually or by the agent. Authenticated endpoints are:

- `GET /api/employees` and `GET /api/employees/{employee_id}` to read employees.
- `POST /api/employees` to add an employee and one or more licenses.
- `PUT /api/employees/{employee_id}` to update a name or department.
- `GET /api/licenses/{license_id}/renewal-history` for prior expiry dates.
- `GET /api/master-excel` to regenerate and download current database records,
  including a `Renewal History` worksheet.
- `GET /api/master-excel/import-history` for prior import summaries.

The database is the source of truth. Successful changes regenerate
`backend/data/employee_licenses.xlsx` (or the path in the session's configured
workbook path) from SQLite, write through a temporary workbook, replace the
target atomically, and retain the prior workbook as `.bak`. Export verification
checks each employee/license identity, core values, dynamic fields, and row
counts. Duplicate normalized `(employee_id, license_key)` pairs are rejected;
license renewal preserves the previous expiry in `renewal_history` and creates
a new alert cycle only when the expiry actually changes.

### AI employee and license agent

The configured Ollama model (`OLLAMA_MODEL`, currently `qwen3:1.7b` in the
project configuration) selects one controlled tool at runtime. Tool arguments
are validated with strict Pydantic schemas; the model has no SQL tool. Available
operations are `get_employee`, `list_employees`, `add_employee`,
`update_employee`, `import_employee_excel`, `export_master_excel`,
`get_license_records`, `calculate_expiry_status`, `renew_license`,
`get_monthly_expiry_forecast`, `generate_manager_email`,
`send_manager_email`, `get_agent_execution_history`, `ask_clarification`, and
`reject_request`. Updates, renewals, and email sends require confirmation.
Actual tool/model invocation status, inputs, outputs, database/workbook changes,
email result, and verification state are recorded in `agent_executions`.

Authenticated API entry points:

- `POST /api/agent/execute` with JSON `{"user_input":"..."}`.
- `POST /api/agent/execute-with-excel` with multipart `file` and `user_input`.
- `GET /api/agent/history` for the latest execution audit entries.

The standard agent mode remains the default. Set `"mode":"read_only"` on
`/api/agent/execute` and choose a server-approved `read_only_tool` family
(`employee`, `employees`, `licenses`, or `forecast`) to expose one database-read
tool; confirmation and email authorization are forced off, and the backend
rejects any model tool call outside that allowlist. Set multipart
`preview_only=true` on
`/api/agent/execute-with-excel` to expose only the non-importing workbook
mapping/validation tool. These modes are used by the production assistant and
Excel preview UI; importing still uses the separate license upload endpoint.

An import validates rows deterministically, reports invalid and duplicate rows,
merges valid rows without erasing blank values, records `import_history`, and
regenerates the Master workbook. Monthly counts are known database expiry
dates, not invented future dates. Statistical forecasting remains unavailable
until there is sufficient renewal-outcome history. The model may summarize
those counts but cannot alter them.

The CLI runner can be used for a read-only request:

```powershell
Set-Location C:\indium\LicenseIQ\backend
.\.venv\Scripts\python.exe agent_cli.py "List employees."
```

`--confirm` is required for employee updates, renewals, and sends.
`--allow-email-send` is an additional explicit approval for real PM email
delivery and also requires `--confirm`; do not use either flag during
development unless an actual operation is intended. Automated test scenarios
mock Ollama and SMTP and do not send real email:

```powershell
.\run_agent_tests.ps1
.\.venv\Scripts\python.exe -m pytest -q
```

No live Ollama request or real SMTP delivery is performed by these tests.
When testing configured runtime calls manually, verify the `model_called`,
`selected_tool`, `verification_status`, and execution result in
`GET /api/agent/history`. The `AI MODEL CALLED`, `TOOL EXECUTED`,
`DATABASE UPDATED`, `EXCEL UPDATED`, and `EMAIL SENT` report fields are
independent; generated text alone does not count as a successful operation.

### Phase 8 validation commands

Run from `backend`:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m pytest tests -q
```

Build the frontend from `frontend`:

```powershell
npm run build
```
