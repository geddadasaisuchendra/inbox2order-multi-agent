# Event-Driven Multi-Agent Order & Warehouse Automation System

An end-to-end event-driven order intake, document extraction, fuzzy customer resolution, concurrency-safe warehouse allocation, and business audit platform built with **FastAPI**, **PostgreSQL** (SQLAlchemy + Alembic + Pydantic v2), **Redis Pub-Sub**, **Docling**, **LangGraph**, **Groq LLMs**, **RapidFuzz**, and a live **Tailwind CSS** operations dashboard.

## Highlights

- **Non-Blocking Event-Driven Intake:** Replaces brittle linear Power Automate + ERP flows using Redis Pub-Sub (`redis.asyncio`) so simultaneous burst emails are ingested immediately without blocking on LLM inference or DB locking.
- **Fast AI Triage (`openai/gpt-oss-20b`):** Classifies inbound emails into `PROCESS`, `CUSTOMER_CARE`, or `JUNK` and detects `HIGH/RUSH` urgency flags before heavy document parsing runs.
- **Multi-Format & Multi-Attachment Parsing:** Extracts layout-preserved Markdown tables from digital/scanned PDFs, DOCX, and images via **Docling** (`DocumentConverter` with OCR enabled, cached once at startup) and spreadsheets (`.xlsx`, `.xls`, `.csv`) via **pandas**, bundling all attachments with distinct boundaries.
- **Multi-PO Structured Extraction (`openai/gpt-oss-120b`):** Extracts multiple distinct POs per email without merging line items across files, linking peer files via `same_po_as_attachments`.
- **Normalized Fuzzy Customer Matching (`rapidfuzz`):** Normalizes abbreviations (`St -> Street`, `Hwy -> Highway`, etc.), pre-filters by ZIP/City/State, enforces a leading street-number safety check (caps mismatched street numbers at `0.70`), auto-assigns at confidence `>= 0.85`, and surfaces Top-3 suggestions on `MANUAL_REVIEW`.
- **Concurrency-Safe Inventory & SKU Business Rules:** Uses PostgreSQL row-level locking (`SELECT ... FOR UPDATE` in sorted SKU order) with automatic handling for:
  - **`OBSOLETE` / `DISCONTINUED`:** Never inserted into Sales Orders or `shipments` (automatically stripped when approving mixed-item manual reviews; all-obsolete reviews are blocked with HTTP `422`).
  - **`RX`:** Held in `ON_HOLD_RX` / `RESERVED` until released from the dashboard.
  - **`999`:** Flagged when `item_id` or `default_warehouse_code` equals or starts with `999`.
  - **`SUPPLEMENTAL`:** Automatically adds the paired `supplemental_item_id` line to the Sales Order.
  - **`SUPERSEDED`:** Automatically replaces the original SKU with the `superseded_items` target SKU on the Sales Order.
- **Gmail OAuth 2.0 Live Polling:** Connect Gmail accounts directly from `/dashboard` (`gmail.readonly`) with automatic token refresh and `processed_emails` deduplication.
- **Operations Dashboard (`/dashboard`):** Real-time **Business Order Logs** and **Shipments & Orders** views, status and multi-flag filter chips, clickable SO detail drawer, manual review approval with Customer No override, per-row **Retry**, and log-only **Delete** (preserves existing shipments & sales orders).

## Live Working Demo

### 1. Gmail Order Intake (`ordersprocessing7@gmail.com`)
Purchase order PDFs (including scanned PDFs like `PO-27-03102-scan.pdf`) arrive in Gmail and are automatically picked up by the OAuth 2.0 background poller:

![Gmail Order Intake](docs/screenshots/01_gmail_inbox.png)

### 2. Business Order Audit Tracker (`/dashboard`)
Live dashboard showing KPI counters, connected Gmail polling status, multi-flag filters (`HIGH/RUSH`, `RX`, `OBSOLETE`, `999`, `SUPPLEMENTAL`, `SUPERSEDED`), and real-time processing logs:

![Business Order Audit Tracker](docs/screenshots/02_dashboard_logs.png)

### 3. Shipments & Sales Orders View
Fulfilled shipments (`SHP-10001` – `SHP-10006`) joined with Sales Orders, customer master names, exception flags, totals, and `SHIPPED` statuses:

![Shipments and Sales Orders](docs/screenshots/03_shipments_orders.png)

### 4. Scanned PDF Order Detail Drawer (`SO-10006`)
Clicking any `SO Number` opens the full Sales Order breakdown—here showing `PO-27-03102-scan.pdf` extracted via Docling OCR with `HIGH/RUSH`, `999` (`999001`), and `SUPPLEMENTAL` (`501024`) tags, customer master info, shipment `SHP-10006`, and line items:

![Order Detail Drawer](docs/screenshots/04_order_detail_drawer.jpg)

## Architecture

```text
  Inbound Emails (Gmail OAuth2 / Simulated PDF, DOCX, XLSX, CSV, Images)
                 │
                 ▼
   [1. Email Monitor & Ingestion Agent]
      ├─ Triage (openai/gpt-oss-20b) ──(JUNK / CUSTOMER_CARE)──► events:order_failed
      └─ Parse (Docling OCR + pandas) ─────────────────────────► events:invoice_received
                                                                         │
                                                           (asyncio.Semaphore(2) + pacing)
                                                                         ▼
   [2. Extraction & Validation Agent] (LangGraph + openai/gpt-oss-120b + RapidFuzz + Rules)
         │                                       │
         ▼                                       ▼
  events:order_validated                   events:order_failed (MANUAL_REVIEW / FAILED_VALIDATION)
         │
         ▼
   [3. Warehouse & Shipment Agent] (LangGraph + SELECT ... FOR UPDATE POST /api/orders & /api/shipments)
         │                                       │
         ▼                                       ▼
  events:order_completed                   events:order_failed
         │                                       │
         └───────────────────┬───────────────────┘
                             ▼
   [4. Supervisor & Business Logger Agent] (psubscribe events:*) ──► POST /api/logs
```

## Project Structure

```text
├── app/
│   ├── main.py                         # FastAPI app, dashboard no-cache middleware & worker lifespan
│   ├── config.py                       # Pydantic settings (.env)
│   ├── database.py                     # Async SQLAlchemy engine, sequences & session dependency
│   ├── models.py                       # 8 PostgreSQL ORM models
│   ├── schemas.py                      # Pydantic v2 API, triage & multi-PO extraction schemas
│   ├── routers/
│   │   ├── orders.py                   # Customers, items, orders, shipments, logs, resolve/retry/delete
│   │   └── gmail_auth.py               # Gmail OAuth 2.0 login, callback & mailbox management
│   └── services/
│       ├── order_service.py            # Transactional row-locked orders, superseded/supplemental & approval
│       ├── customer_matcher.py         # Normalized RapidFuzz Bill-To / Ship-To customer resolution
│       ├── exception_rules.py          # HIGH/RUSH, RX, OBSOLETE, 999, SUPPLEMENTAL, SUPERSEDED rules
│       └── gmail_client.py             # Async Gmail API client + automatic token refresh
├── agents/
│   ├── events.py                       # Typed Redis Pub-Sub event contracts
│   ├── bus.py                          # RedisEventBus & InMemoryEventBus
│   ├── worker.py                       # Background worker runner
│   ├── email_monitor.py                # Agent 1: Email Triage, Docling/pandas parsing & Gmail polling
│   ├── extraction_agent.py             # Agent 2: LangGraph multi-PO extraction & master-data validation
│   ├── warehouse_agent.py              # Agent 3: LangGraph SO & shipment orchestration
│   └── supervisor_agent.py             # Agent 4: Global observer, retry/timeout guard & log writer
├── static/
│   ├── index.html                      # Tailwind Operations Dashboard (Logs + Shipments tabs)
│   └── app.js                          # Live polling UI, filters, SO detail drawer, Retry & Delete
├── alembic/                            # Alembic database migrations (through 0004_superseded_supp_review)
├── data/                               # Dummy_Customer_Data.xlsx & Dummy_Items_Data.xlsx
├── docs/screenshots/                   # Demo screenshots rendered in README
├── sample_invoices/                    # Sample PDFs + 5 burst-test JSON email manifests
├── evals/                              # 12-case golden dataset & offline/live evaluation runner
├── scripts/
│   ├── seed_db.py                      # pandas/openpyxl Excel -> PostgreSQL master data seeder
│   ├── generate_samples.py             # Generates burst email manifests & demo sample PDFs
│   ├── run_workers.py                  # Standalone worker entrypoint
│   └── run_burst_test.py               # Fires 5 concurrent sample invoices & prints summary
├── tests/                              # Automated pytest suite
├── docker-compose.yml                  # PostgreSQL 16 + Redis 7
├── requirements.txt
└── .env.example
```

## Database Schema

1. **`customers`**: Customer master (`customer_no`, `customer_name`, address, phone, email).
2. **`items`**: Item catalog (`item_id`, `product_lifecycle_state_id`, `default_warehouse_code`, `stock_qty`, `unit_price`, `is_rx`, `is_obsolete`, `is_supplemental`, `supplemental_item_id`, `is_superseded`, `superseded_items`).
3. **`sales_order_headers`** & **`sales_order_lines`**: Orders with Bill-To/Ship-To customers, `po_number`, `source_attachment`, `exception_flags`, `flagged_items_map`, `status` (`CONFIRMED`, `ON_HOLD_RX`, `SHIPPED`, `REJECTED`), and line fulfillment type (`WAREHOUSE_100` / `DIRECT_DELIVERY`).
4. **`shipments`**: Warehouse fulfillment records (`SHP-10001`, `RESERVED` or `SHIPPED`).
5. **`business_order_logs`**: SharePoint-style audit tracker storing email category, PO/SO/customer links, flags, SKU breakdown comments, and stored `pending_order_payload` / `raw_email_event` for review approval and retry.
6. **`connected_mailboxes`** & **`processed_emails`**: Gmail OAuth tokens and message deduplication state.

## Setup & Quickstart

1. **Create virtual environment, install dependencies & configure environment**:
   ```bash
   python -m venv .venv
   # Windows PowerShell: .venv\Scripts\Activate.ps1
   # Linux/macOS:        source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env
   ```
   Edit `.env` and set `GROQ_API_KEY` (and optionally `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` if connecting Gmail).

2. **Start PostgreSQL & Redis**:
   ```bash
   docker compose up -d
   ```

3. **Run migrations & seed master data from Excel**:
   ```bash
   alembic upgrade head
   python scripts/seed_db.py
   ```

4. **Start the FastAPI server + Multi-Agent Workers**:
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```
   With `START_WORKERS_IN_APP=true` (default), FastAPI `lifespan` starts all 4 background agents automatically alongside the API server.
   - **Operations Dashboard**: `http://localhost:8000/dashboard/` (includes **Business Order Logs** and **Shipments & Orders** tabs + **Connect Gmail**)
   - **Swagger API Docs**: `http://localhost:8000/docs`

5. *(Optional)* **Run Workers Separately** (set `START_WORKERS_IN_APP=false` in `.env`):
   ```bash
   python -m agents.worker
   ```

6. **Run the 5-Email Burst Test** (either click **Run Burst Test** in `/dashboard/` or run):
   ```bash
   python scripts/run_burst_test.py
   ```

## Sample Invoices (`sample_invoices/`)

Regenerate all sample PDFs and burst manifests at any time with `python scripts/generate_samples.py`:

| File | Scenario |
|---|---|
| `invoice_01_stocked.pdf` / `email_01_stocked_valid.json` | Standard stocked order (`501001`, `501002`) |
| `invoice_02_stocked.pdf` / `email_02_stocked_valid.json` | Concurrent stocked order contending on `501001` (tests `SELECT ... FOR UPDATE`) |
| `invoice_03_rx_direct.pdf` / `email_03_rx_direct_delivery.json` | Regulated `(RX)` item (`501015`) + Direct Delivery (`501006`) |
| `invoice_04_obsolete.pdf` / `email_04_obsolete_item.json` | `OBSOLETE` item (`501019`) held for review / excluded from SO & shipments |
| `invoice_05_corrupt.pdf` / `email_05_corrupt_attachment.json` | Corrupt PDF payload routed directly to `FAILED_VALIDATION` |
| `sample_po_rush_rx_obsolete.pdf` | Standalone demo PDF: `HIGH/RUSH` + `(RX)` + `OBSOLETE` for customer `200145` |
| `sample_po_multi_order.pdf` | Standalone demo PDF containing two distinct POs (`PO-2026-2001`, `PO-2026-2002`) |
| `sample_po_fuzzy_address_999.pdf` | Standalone demo PDF: fuzzy customer address resolution + custom `999001` SKU |

## Key API Endpoints

| Endpoint | Description |
|---|---|
| `GET /api/customers/{customer_no}` & `POST /api/customers/match` | Customer lookup and RapidFuzz address matching |
| `GET /api/items/{item_id}` | Lifecycle state, warehouse code, stock, and exception flags |
| `POST /api/orders`, `GET /api/orders`, `GET /api/orders/{so_number}` | Row-locked SO creation and order detail inspection |
| `POST /api/shipments/{so_number}` & `/approve` | Reserve/ship orders and release `ON_HOLD_RX` shipments |
| `GET /api/shipments/orders` | List all shipments joined with Sales Order & customer details |
| `GET /api/logs`, `POST /api/logs/{log_id}/resolve` | View audit tracker logs and approve `MANUAL_REVIEW` logs into shipments (excluding obsolete SKUs) |
| `POST /api/logs/{log_id}/retry` & `DELETE /api/logs/{log_id}` | Re-run a transaction via Redis/stored payload; delete only the dashboard log row |
| `POST /api/test/burst` | Dispatch the 5-invoice burst test over Redis Pub-Sub |
| `GET /api/auth/gmail/login`, `/callback`, `GET /api/mailboxes` | Gmail OAuth 2.0 connection & mailbox polling controls |

## Running Tests

```bash
pytest -v
```

## Running Evaluations

Run the 12-case golden dataset evaluation suite against Email Triage, Multi-PO Extraction, RapidFuzz Customer Matching, and Exception Tagging:

```bash
# Live Groq evaluation (uses GROQ_API_KEY from .env)
python -m evals.run_evals

# Deterministic offline smoke check (no external Groq API calls)
python -m evals.run_evals --offline
```

### Evaluation Results (`python -m evals.run_evals`)

Measured across the 12-case golden dataset (`evals/golden_dataset.json`) using `openai/gpt-oss-20b` (triage) and `openai/gpt-oss-120b` (multi-PO extraction):

| Metric | Target | Live Groq Result | Offline Result (`--offline`) |
|---|---|---|---|
| **Cases Passed** | 12 / 12 | **12 / 12** | **12 / 12** |
| **Email Triage Accuracy (`%`)** | 100% | **100.0%** | **100.0%** |
| **Extraction Accuracy (`%`)** | 100% | **100.0%** | **100.0%** |
| **Fuzzy Matcher Precision (`%`)** | 100% | **100.0%** | **100.0%** |
| **Exception Flag & SKU Comment Accuracy (`%`)** | 100% | **100.0%** | **100.0%** |
| **Avg Triage Latency (`ms`)** | < 800 ms (warm) | **1261.0 ms** | **0.0 ms** |
| **Avg Extraction Latency (`ms`)** | < 2000 ms (warm) | **3022.5 ms** | **0.1 ms** |
