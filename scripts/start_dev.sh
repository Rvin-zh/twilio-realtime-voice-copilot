#!/usr/bin/env bash
# Start uvicorn + ngrok for local Tier 3 / Twilio dev.
# Requires: .env with DATABASE_URL, NGROK_* tokens, RESEND_API_KEY, GOOGLE_API_KEY

set -euo pipefail
cd "$(dirname "$0")/.."

if [[ ! -f .env ]]; then
  echo "Missing .env — copy .env.example and fill in values."
  exit 1
fi

set -a
source .env
set +a

PUBLIC_TOKEN="${NGROK_PUBLIC_AUTHTOKEN:-${NGROK_AUTHTOKEN:-}}"
if [[ -z "$PUBLIC_TOKEN" ]]; then
  echo "Set NGROK_PUBLIC_AUTHTOKEN (or NGROK_AUTHTOKEN) in .env"
  exit 1
fi

echo "Starting uvicorn on :8000..."
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 &
UV_PID=$!
trap 'kill $UV_PID 2>/dev/null; python3 -c "from pyngrok import ngrok; ngrok.kill()" 2>/dev/null' EXIT

sleep 2
curl -sf http://127.0.0.1:8000/ >/dev/null || { echo "Uvicorn failed to start"; exit 1; }

echo "Starting ngrok tunnel(s)..."
python3 scripts/ngrok_tunnels.py &
NG_PID=$!
sleep 4

echo ""
echo "Set in .env (must match tunnel URLs above):"
echo "  PUBLIC_BASE_URL=<Twilio / voice webhook URL>"
echo "  EMAIL_UPLOAD_BASE_URL=<photo upload link URL>"
echo ""
echo "Twilio voice webhook: POST \${PUBLIC_BASE_URL}/twilio/voice"
echo "Press Ctrl+C to stop."
wait $NG_PID
