#!/usr/bin/env bash
# Single-command entrypoint: start the mock accounting API if it isn't already
# running, wait for it to come up, then extract + verify every invoice in
# invoices/. Nothing gets registered from here — run `python3 web/app.py`
# afterward to review and register (single or bulk).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

PORT=8080
LOG_FILE="accounting_api.log"
STARTED_API=0

if ! curl -s -o /dev/null "http://localhost:${PORT}/health"; then
    echo "Starting accounting_api.py on :${PORT}..."
    python3 -u accounting_api.py > "$LOG_FILE" 2>&1 &
    API_PID=$!
    STARTED_API=1

    for _ in $(seq 1 30); do
        if curl -s -o /dev/null "http://localhost:${PORT}/health"; then
            break
        fi
        sleep 0.2
    done

    if ! curl -s -o /dev/null "http://localhost:${PORT}/health"; then
        echo "accounting_api.py did not come up — check ${LOG_FILE}" >&2
        exit 1
    fi
else
    echo "Accounting API already running on :${PORT}, reusing it."
fi

set +e
python3 run.py "$@"
STATUS=$?
set -e

if [ "$STARTED_API" -eq 1 ]; then
    echo "Stopping accounting_api.py (pid ${API_PID})..."
    kill "$API_PID" 2>/dev/null || true
fi

exit $STATUS
