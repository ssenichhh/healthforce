# Health Force — Technical Task

This repository contains two small automation deliverables plus concise, structured answers about reliability and scaling.

- **Part A1 — LinkedIn Posts Extractor**: Playwright-based CLI that collects recent posts from a LinkedIn profile and emits clean JSON with structured logs.
- **Part A2 — Document Extraction (AWS Textract)**: CLI that normalizes two document types: **invoice** and **Italian prescription** (`rx_it`). Includes resilient AWS retries, graceful degradation, and a quality score.

---

## 0) Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Playwright runtime for A1
python -m playwright install chromium
```

Environment for A2 (`.env` at repo root):

```
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
AWS_DEFAULT_REGION=eu-west-1
# AWS_SESSION_TOKEN=... (if temporary)
```

Outputs are written to `out/` and JSON logs to `out/run.log`.

---

## 1) Part A1 — LinkedIn Posts Extractor (CLI)

**Run**

```bash
# First run: interactive login; storage state saved separately from credentials
python linkedin_extractor.py \
  --profile-url https://www.linkedin.com/in/juansebastianmd/ \
  --min-posts 20 \
  --session out/li_storage.json

# Subsequent runs reuse storage state (no password ever stored)
python linkedin_extractor.py \
  --profile-url https://www.linkedin.com/in/juansebastianmd/ \
  --min-posts 20 \
  --session out/li_storage.json
```

**Output**: `out/li_posts.json`  
**Logs**: `out/run.log`

### A1 — Guiding Questions (concise answers)

**Session Management**  
- Credentials are never stored. We rely on Playwright’s `storageState` only (e.g., `out/li_storage.json`). Users authenticate once via the LinkedIn webpage; future executions reuse the storage state. The file contains session cookies only.

**Navigation & Post Loading**  
- Start from `--profile-url` → “Recent activity” → “Posts”.  
- Incremental scrolling of the posts container until either `--min-posts` is reached or **60 seconds** elapse. Progress is monitored by counting post cards in the DOM.

**Post Extraction**  
- For each post: `post_id` (activity URN), `author_name`, `posted_at` (relative → ISO‑8601), `text`, `hashtags[]`, `links[]`, `reactions_count`, `comments_count`.  
- Missing fields are set to `null` and logged with `PARSE_WARN`. Number-like text (e.g., “1,2K”) is normalized to integers.

**Output Generation**  
- JSON schema: `{ profile_url, fetched_at(ISO), total_posts, posts[] }`. Saved to `out/li_posts.json`.

**Observability & Logging**  
- Structured JSON logs for all key events (`RUN_START`, `NAVIGATE`, `SCROLL`, `PARSE_START`, `PARSE_DONE`, `OUTPUT_SAVED`, errors as needed).

**Rate Limiting**  
- Explicit waits + random jitter **100–400 ms** between actions, targeting ~1 action/sec to mimic human pace.

---

## 2) Part A2 — Document Extraction with AWS Textract (CLI)

**Run: Invoice (multi‑page supported)**

```bash
python textract_parser.py \
  --doc-type invoice \
  --file python-dev-test-files/invoice_page-0001.jpg \
  --extra python-dev-test-files/invoice_page-0002.jpg
```

**Run: Italian prescription (PDF)**

```bash
python textract_parser.py \
  --doc-type rx_it \
  --file python-dev-test-files/medical_prescription.pdf
```

**Outputs**  
- `out/invoice_a.json`  
- `out/rx_it.json`  
**Logs**: `out/run.log`

### A2 — Guiding Questions (concise answers)

**Textract Integration & Resilience**  
- API wrapper with **capped exponential backoff + full jitter** (max 6 attempts).  
- Retries on 429/5xx and network timeouts; fail-fast on non‑retryable client errors.  
- Graceful downgrade path: `AnalyzeExpense` → `AnalyzeDocument(FORMS,TABLES)` → `DetectDocumentText`. All transitions are logged (`AWS_DOWNGRADE`).

**Invoice Normalization**  
- Primary: `AnalyzeExpense` summary/line items.  
- Fallback: robust **TABLES** parser that (a) stitches multi‑row headers (e.g., “PREZZO / PRIVATO / IVA”), (b) finds price as the **rightmost decimal** in row cells, (c) filters totals/IVA rows, (d) extracts `invoice_total` from context lines with `€`/`TOTALE`.  
- Fields: `invoice_number`, `issue_date`, `due_date`, `supplier_name`, `line_items[description, qty, unit_price?, total]`, `currency`, `invoice_total`, `warnings`.

**Italian Prescription Normalization**  
- Prefer `AnalyzeDocument(TABLES)` and parse table columns:  
  - `PRESCRIZIONE|PRESTAZIONE|ESAME` → `drug_name`  
  - `QTA|QUANTITÀ` → `quantity`  
  - optional `NOTA|NOTE` → `notes`  
- Italian specifics: decimal commas → dot; dates `dd/mm/yyyy` (day-first). Require ≥1 `medications[]`. Fallback to line-based parser with warnings if tables are unavailable.

**Quality Score Calculation**  
- `quality = 0.5*avg_conf + 0.3*completeness + 0.2*reconciliation`  
  - `avg_conf`: average Textract confidence (scaled to [0,1]);  
  - `completeness`: share of required fields present;  
  - `reconciliation`: consistency checks (e.g., sum of line totals ≈ `invoice_total` within 1% or €0.5).

**Output & Logging**  
- Write normalized JSON to `out/invoice_a.json` / `out/rx_it.json`.  
- Emit structured logs (`AWS_CALL`, `AWS_RETRY`, `AWS_FAIL`, `AWS_DOWNGRADE`, `PARSE_*`, `OUTPUT_SAVED`).

**Implementation Notes (what was optimized)**  
- **Header stitching**: detect header not only at row 0; combine 2–3 top rows to recover split labels (e.g., “PREZZO | PRIVATO | IVA”).  
- **Price detection**: choose the **last decimal number** on the right side of a row to capture values like `43,82` even if column mapping is partial.  
- **Safer invoice number**: accept only values after `NUMERO/N° DOC|FATTURA` that contain at least one digit (avoids false positives like “DATA”).

---

## 3) Part B — Reliability & Idempotency (Structured)

### B1. Burst Handling & Backoff
**Strategy A — Capped Exponential Backoff + Full Jitter**  
- Attempts: up to 6; delay = `U(0, min(8s, 0.5 * 2^(n-1)))`.  
- Triggers: HTTP 429/5xx, timeouts.  
- Why: jitter spreads retries and prevents thundering herds.

**Strategy B — Token Bucket + Retry Budget**  
- Client‑side rate limit (e.g., 1 action/sec; burst ≤ 3).  
- Retry budget caps the fraction of retries per window (e.g., ≤ 20% of successful calls).  
- Why: keeps systems stable during incidents and protects shared quotas.

### B2. Deduplication & Collision Handling
- **Idempotency keys** = hash(input files + parameters). Store “in‑progress” records with TTL; finalize with atomic write/rename.  
- **Exactly‑once–ish** via SQS FIFO/Deduplication or DynamoDB conditional writes.  
- **Checkpointing**: multi‑page docs parsed page‑wise; safe resume after a crash.  
- **Partial result protection**: write to temp (`*.tmp`) then atomic `rename()` to final path.  
- **Recovery**: if a completed artifact exists for the same idempotency key and checksum, skip reprocessing.

---

## 4) Part C — Scaling (Structured)

### C1. Resilience Under Parallel Load
- **Architecture**: S3 (inputs) + SQS (jobs) → ECS Fargate workers (or Lambda for light tasks). Step Functions for multi‑step flows.  
- **Fault isolation**: one job per task; CPU/memory limits per task; SQS DLQ with `maxReceiveCount=5`; circuit breaker reduces concurrency on elevated error rates.  
- **Poison pill**: detect messages with repeated fatal failures or `receive_count > N`; move to DLQ, alert, and quarantine inputs.

### C2. Cost Efficiency and Simplicity
- **Tactics**: Fargate Spot for workers; S3 Lifecycle to IA/Glacier; CloudWatch Logs retention 7–14 days; AWS Budgets + Service Quotas.  
- **Avoid**: always‑on oversized EC2 clusters; stateful brokers when SQS is enough; expensive APIs if `AnalyzeDocument` suffices.  
- **Examples**
  - **SQS (with DLQ)**:
    ```json
    {
      "QueueName": "jobs",
      "Attributes": {
        "VisibilityTimeout": "120",
        "ReceiveMessageWaitTimeSeconds": "10",
        "RedrivePolicy": "{\"deadLetterTargetArn\":\"arn:aws:sqs:...:jobs-dlq\",\"maxReceiveCount\":\"5\"}"
      }
    }
    ```
  - **ECS Task limits**:
    ```json
    {
      "cpu": "512",
      "memory": "1024",
      "essential": true,
      "image": "xxx/worker:latest",
      "environment": [
        {"name": "SQS_URL", "value": "https://sqs.../jobs"}
      ]
    }
    ```

### C3. Scaling Without Overhead
- **Autoscaling triggers**:  
  - SQS backlog per task (target 50–100 messages/task) for worker services.  
  - CPU utilization target 60–70% for CPU‑bound services.  
  - Lambda reserved & max concurrency to protect downstreams (e.g., Textract quotas).
- **Key metrics/alerts**: DLQ depth > 0, retry rate, p95 latency, budget burn rate, and service quota exhaustion.

---

## 5) Event Codes (reference)

`RUN_START`, `RUN_DONE`, `ENV_LOAD`, `CREDS_OK`, `CREDS_MISSING`, `READ_FILE`,  
`AWS_CALL`, `AWS_RETRY`, `AWS_FAIL`, `AWS_DOWNGRADE`,  
`PARSE_START`, `PARSE_WARN`, `PARSE_DONE`, `OUTPUT_SAVED`.

---

## 6) Notes

- **Security**: LinkedIn extractor stores only Playwright storage state; no credentials or secrets are logged.  
- **Data minimization**: Outputs include only fields needed for downstream automation.  
- **Determinism**: All outputs include ISO‑8601 timestamps; parsers are idempotent over the same inputs.
