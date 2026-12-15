#!/usr/bin/env bash
# Keep uvicorn + ngrok (Twilio) running for local dev.
#
# On `start`:
#   1. kills any old uvicorn / ngrok
#   2. starts uvicorn on :8000 (Postgres must be running)
#   3. starts TWO ngrok tunnels → localhost:8000:
#        voice  → PUBLIC_BASE_URL      (dynamic, or NGROK_PUBLIC_DOMAIN)
#        email  → EMAIL_UPLOAD_BASE_URL (NGROK_EMAIL_DOMAIN — stable in emails)
#   4. PATCHes Twilio VoiceUrl to PUBLIC_BASE_URL/twilio/voice
#
# Voice and email URLs must be different — do not point Twilio at the email domain.
set -euo pipefail
cd "$(dirname "$0")/.."

if [[ ! -f .env ]]; then
  echo "Missing .env"
  exit 1
fi

eval "$(bash scripts/load_env.sh)"

mkdir -p /tmp/voiceops
UV_LOG=/tmp/voiceops/uvicorn.log
NG_LOG=/tmp/voiceops/ngrok.log
PIDFILE=/tmp/voiceops/uvicorn.pid
NG_PIDFILE=/tmp/voiceops/ngrok.pid
TUNNEL_URL_FILE=/tmp/voiceops/tunnel.url
EMAIL_TUNNEL_URL_FILE=/tmp/voiceops/email_tunnel.url

_curl_public() {
  curl -sf -H "ngrok-skip-browser-warning: true" "$1" >/dev/null
}

_kill_port_8000() {
  # macOS fuser does not support 8000/tcp; lsof works on Linux and macOS.
  local pids
  pids=$(lsof -ti tcp:8000 2>/dev/null || true)
  if [[ -n "$pids" ]]; then
    kill $pids 2>/dev/null || true
  fi
}

stop_old() {
  if [[ -f "$PIDFILE" ]]; then
    kill "$(cat "$PIDFILE")" 2>/dev/null || true
    rm -f "$PIDFILE"
  fi
  if [[ -f "$NG_PIDFILE" ]]; then
    kill "$(cat "$NG_PIDFILE")" 2>/dev/null || true
    rm -f "$NG_PIDFILE"
  fi
  python3 -c "from pyngrok import ngrok; ngrok.kill()" 2>/dev/null || true
  pkill -f "scripts/start_voice_tunnel.py" 2>/dev/null || true
  pkill -f "scripts/start_dev_tunnels.py" 2>/dev/null || true
  _kill_port_8000
  pkill -f "uvicorn app.main:app" 2>/dev/null || true
  pkill -f "ngrok http 8000" 2>/dev/null || true
  rm -f "$TUNNEL_URL_FILE" "$EMAIL_TUNNEL_URL_FILE"
  sleep 1
}

check_postgres() {
  if python3 - <<'PY'
import os
from sqlalchemy import create_engine, text
from dotenv import load_dotenv
load_dotenv(".env")
url = os.environ.get("DATABASE_URL", "")
if not url:
    raise SystemExit(1)
engine = create_engine(url, pool_pre_ping=True)
with engine.connect() as conn:
    conn.execute(text("SELECT 1"))
PY
  then
    echo "postgres ok"
    return 0
  fi
  echo "ERROR: Cannot connect to Postgres (${DATABASE_URL:-unset})"
  echo "  Start Postgres locally, or run: docker compose up -d db"
  echo "  Then retry: ./scripts/run_dev.sh start"
  return 1
}

start_uvicorn() {
  export VOICEOPS_DEV_TOKEN="${VOICEOPS_DEV_TOKEN:-$(python3 -c 'import uuid; print(uuid.uuid4())')}"
  nohup env VOICEOPS_DEV_TOKEN="$VOICEOPS_DEV_TOKEN" python3 -m uvicorn app.main:app \
    --host 0.0.0.0 --port 8000 \
    >> "$UV_LOG" 2>&1 < /dev/null &
  echo $! > "$PIDFILE"
  for _ in $(seq 1 20); do
    if curl -sf http://127.0.0.1:8000/ >/dev/null; then
      echo "uvicorn ok (pid $(cat "$PIDFILE"))"
      return 0
    fi
    sleep 1
  done
  echo "uvicorn failed to start — see $UV_LOG"
  tail -30 "$UV_LOG"
  exit 1
}

start_ngrok_tunnels() {
  rm -f "$TUNNEL_URL_FILE" "$EMAIL_TUNNEL_URL_FILE"

  export VOICEOPS_DEV_TOKEN
  nohup env VOICEOPS_DEV_TOKEN="$VOICEOPS_DEV_TOKEN" \
    python3 scripts/start_dev_tunnels.py >> "$NG_LOG" 2>&1 < /dev/null &
  echo $! > "$NG_PIDFILE"

  for _ in $(seq 1 45); do
    if [[ -f "$TUNNEL_URL_FILE" ]]; then
      local voice_url email_url=""
      voice_url="$(tr -d '\n' < "$TUNNEL_URL_FILE")"
      [[ -f "$EMAIL_TUNNEL_URL_FILE" ]] && email_url="$(tr -d '\n' < "$EMAIL_TUNNEL_URL_FILE")"
      echo "ngrok voice (Twilio): $voice_url"
      [[ -n "$email_url" ]] && echo "ngrok email (uploads): $email_url"
      return 0
    fi
    if ! kill -0 "$(cat "$NG_PIDFILE")" 2>/dev/null; then
      echo "ngrok process exited — see $NG_LOG"
      tail -40 "$NG_LOG"
      exit 1
    fi
    sleep 1
  done
  echo "ngrok failed to publish tunnel URL — see $NG_LOG"
  tail -40 "$NG_LOG"
  exit 1
}

update_webhook() {
  if ! python3 scripts/update_twilio_webhook.py; then
    echo "Twilio webhook update failed — check the output above."
    exit 1
  fi
  eval "$(bash scripts/load_env.sh)"
}

check_openai_key() {
  if [[ -z "${OPENAI_API_KEY:-}" ]]; then
    echo "ERROR: OPENAI_API_KEY is not set in .env — voice agent cannot connect."
    exit 1
  fi
}

verify_public_reaches_local() {
  local url="${PUBLIC_BASE_URL:-}"
  if [[ -z "$url" ]]; then
    echo "PUBLIC_BASE_URL is unset"
    return 1
  fi
  local local_token public_token
  local_token="$(curl -sf "http://127.0.0.1:8000/dev/whoami" | python3 -c "import sys,json; print(json.load(sys.stdin).get('token',''))" 2>/dev/null || true)"
  public_token="$(curl -sf -H "ngrok-skip-browser-warning: true" "${url}/dev/whoami" | python3 -c "import sys,json; print(json.load(sys.stdin).get('token',''))" 2>/dev/null || true)"
  if [[ -n "$local_token" && "$local_token" == "$public_token" ]]; then
    echo "public URL reaches THIS uvicorn: ${url}"
  elif _curl_public "${url}/"; then
    echo "WARNING: ${url} is reachable but NOT this uvicorn (another ngrok session?)"
    echo "  Stop other ngrok sessions, wait 30s, run ./scripts/run_dev.sh start again"
    return 1
  else
    echo "public URL not reachable: ${url}/"
    return 1
  fi
  if curl -sf -X POST -H "ngrok-skip-browser-warning: true" \
    "${url}/twilio/voice" -d "From=+15551234567" | grep -q "VoiceOps Support"; then
    echo "twilio/voice TwiML ok"
  else
    echo "WARNING: /twilio/voice did not return expected TwiML"
    return 1
  fi
}

case "${1:-start}" in
  start)
    stop_old
    check_postgres
    check_openai_key
    start_uvicorn
    start_ngrok_tunnels
    update_webhook
    verify_public_reaches_local || true
    echo ""
    echo "Ready — call your Twilio number."
    echo "  Voice (Twilio):  ${PUBLIC_BASE_URL}/twilio/voice"
    echo "  Email (uploads): ${EMAIL_UPLOAD_BASE_URL:-<not configured>}"
    echo "Logs: $UV_LOG  $NG_LOG"
    ;;
  stop)
    stop_old
    echo "Stopped."
    ;;
  status)
    curl -sf http://127.0.0.1:8000/ && echo " local ok" || echo " local DOWN — run ./scripts/run_dev.sh start"
    if [[ -f "$TUNNEL_URL_FILE" ]]; then
      echo " ngrok voice: $(tr -d '\n' < "$TUNNEL_URL_FILE")"
    fi
    if [[ -f "$EMAIL_TUNNEL_URL_FILE" ]]; then
      echo " ngrok email: $(tr -d '\n' < "$EMAIL_TUNNEL_URL_FILE")"
    fi
    if [[ ! -f "$TUNNEL_URL_FILE" ]] && curl -sf http://127.0.0.1:4040/api/tunnels >/dev/null 2>&1; then
      python3 - <<'PY'
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:4040/api/tunnels") as r:
    for t in json.load(r).get("tunnels", []):
        print(" ngrok tunnel:", t.get("public_url"), "→", t.get("config", {}).get("addr"))
PY
    else
      echo " ngrok DOWN"
    fi
    eval "$(bash scripts/load_env.sh)" 2>/dev/null || true
    if [[ -n "${PUBLIC_BASE_URL:-}" ]]; then
      _curl_public "${PUBLIC_BASE_URL}/" && echo " voice public ok (${PUBLIC_BASE_URL})" \
        || echo " voice public DOWN (${PUBLIC_BASE_URL})"
    fi
    if [[ -n "${EMAIL_UPLOAD_BASE_URL:-}" ]]; then
      _curl_public "${EMAIL_UPLOAD_BASE_URL}/" && echo " email public ok (${EMAIL_UPLOAD_BASE_URL})" \
        || echo " email public DOWN (${EMAIL_UPLOAD_BASE_URL})"
    fi
    if [[ -n "${TWILIO_ACCOUNT_SID:-}" && -n "${TWILIO_AUTH_TOKEN:-}" && -n "${TWILIO_PHONE_NUMBER_SID:-}" ]]; then
      python3 - <<'PY'
import os, httpx
from dotenv import load_dotenv
load_dotenv(".env")
sid, token, pn = os.environ["TWILIO_ACCOUNT_SID"], os.environ["TWILIO_AUTH_TOKEN"], os.environ["TWILIO_PHONE_NUMBER_SID"]
r = httpx.get(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers/{pn}.json", auth=(sid, token), timeout=10)
if r.status_code == 200:
    print(" Twilio VoiceUrl:", r.json().get("voice_url"))
PY
    fi
    ;;
  *)
    echo "Usage: $0 {start|stop|status}"
    exit 1
    ;;
esac
