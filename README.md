# Invoice intake automation

Reads supplier invoices (digital PDF, scanned PDF, or JPG scan), extracts
structured data with a vision LLM, and verifies what it read against the
accounting API's own rules. Nothing is registered automatically — a human
reviews what passed and what didn't from a web dashboard, fixes anything
held for review, and registers it, one invoice at a time or several at once.

## Setup (one time)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file in this directory with an OpenRouter API key:

```
OPENROUTER_API_KEY=sk-or-...
VISION_MODEL=stealth/ox-alpha
```

## Run it

```bash
./run.sh
```

This is the single command: it starts `accounting_api.py` in the background
if it isn't already running (leaves it alone if you started it yourself),
waits for `/health`, extracts and verifies every file in `invoices/`, prints
a per-invoice report, and shuts the API back down if it started it. Pass
`--force` to bypass the extraction cache and re-call the LLM even if
`extracted/<file>.raw.json` already exists.

`./run.sh` never calls `POST /invoices` — see "Web review UI" below for the
actual registration step.

If you'd rather run the API yourself in a separate terminal (e.g. to watch
its logs live), start it with `python3 accounting_api.py`, then just run
`python3 run.py` directly — `run.sh` detects the API is already up and
won't start a second one.

## Web review UI

```bash
python3 web/app.py
```

Open **http://localhost:5001** (start `accounting_api.py` first — the web
app expects it running, same as `run.py`, and shows a clear banner if it
isn't). The dashboard lists every invoice processed so far (via `run.sh` or
uploaded here) with its outcome:

- **Ready to register** — passed every check in `src/verify.py`. Select any
  number of these with the checkboxes and click **Register selected** to
  register them all in one go, or open one and click **Register** to do it
  individually.
- **Needs review** — failed a check. Click **Fix →** for a form pre-filled
  with the extracted fields (a partner dropdown instead of a free-text
  registration number, an editable line-item table). Submitting re-verifies
  through the exact same `src/verify.py` rules the AI's own output goes
  through — a human's fix is checked, not trusted blindly either — and moves
  it to "ready to register" if it now passes. It still doesn't register
  itself; that's always the separate, explicit click.

You can also upload any Japanese invoice (PDF, JPG, or PNG) directly from
the dashboard — it goes through the same extract → verify code as the batch
CLI, just triggered per file.

Registering (single or bulk) always re-verifies from the cached extraction
against the current partner list first, so a click can never register
something that would no longer pass `src/verify.py`'s checks.

This is a local single-user tool (no auth, no accounts, no session state).

## Output

- `extracted/<stem>.raw.json` — cached raw output from the vision LLM, one
  call per file (re-running doesn't re-bill unless `--force`)
- `status/<stem>.json` — the latest outcome for every invoice processed, via
  either the CLI or the web UI — what the dashboard reads. Plain JSON files,
  not a database: at this project's real scale (one admin, hundreds to a few
  thousand invoices) reading every file to list them is fast enough that a
  database buys nothing but a schema to maintain.
- `uploads/` — files submitted through the web UI (kept separate from the
  sample invoices in `invoices/`)
- stdout — a per-invoice outcome table and a summary line (CLI only)


## How it works

See `SUBMISSION.md` §4 for the full design rationale. In short: every
invoice, regardless of source format, is rendered to page image(s) and read
by one vision LLM call (`src/extract.py`). The result is verified
deterministically — supplier resolved by tax registration number and
cross-checked against the printed supplier name, totals recomputed from the
line items using the accounting API's own rounding rule and cross-checked
against what the LLM read as printed (`src/verify.py`) — and only then is it
offered up for a human to register (`src/api_client.py`, `src/pipeline.py`,
`web/app.py`).
