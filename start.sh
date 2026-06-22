#!/usr/bin/env bash
set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
DASHBOARD_DIR="$PROJECT_DIR/dashboard"
PYTHON="/home/taimoor/.pyenv/shims/python3"
PORT=9000
URL="http://localhost:$PORT"

echo "=== PSX Panel ==="

# ── 1. Install / check dependencies ───────────────────────────────────────────
echo "[1/3] Checking dependencies..."
cd "$PROJECT_DIR"
$PYTHON -c "import fastapi, uvicorn, httpx, bs4, pandas, pytz" 2>/dev/null || {
  echo "  Installing requirements..."
  $PYTHON -m pip install -q -r requirements.txt
}
echo "  OK"

# ── 2. Kill any existing process on port 8000 ─────────────────────────────────
echo "[2/3] Checking port $PORT..."
OLD_PID=$(lsof -t -i:$PORT 2>/dev/null || true)
if [ -n "$OLD_PID" ]; then
  echo "  Stopping existing process (PID $OLD_PID)..."
  kill "$OLD_PID" 2>/dev/null || true
  sleep 1
fi
echo "  Port $PORT is free"

# ── 3. Start the dashboard ────────────────────────────────────────────────────
echo "[3/3] Starting PSX Dashboard..."
cd "$DASHBOARD_DIR"
$PYTHON -m uvicorn main:app --host 0.0.0.0 --port $PORT --log-level warning &
SERVER_PID=$!
echo "  PID: $SERVER_PID"

# Wait for server to be ready
echo -n "  Waiting for server"
for i in $(seq 1 20); do
  sleep 1
  if curl -s -o /dev/null -w "%{http_code}" "$URL/" 2>/dev/null | grep -q "200"; then
    echo " ready!"
    break
  fi
  echo -n "."
done

echo ""
echo "  Dashboard: $URL"
echo "  Press Ctrl+C to stop."
echo ""

# Open browser if available
if command -v xdg-open &>/dev/null; then
  xdg-open "$URL" &>/dev/null &
elif command -v sensible-browser &>/dev/null; then
  sensible-browser "$URL" &>/dev/null &
fi

# Keep script alive so Ctrl+C stops the server
trap "echo ''; echo 'Stopping server...'; kill $SERVER_PID 2>/dev/null; exit 0" INT TERM
wait $SERVER_PID
