"""Read the active Twilio ngrok tunnel URL, write PUBLIC_BASE_URL to .env,
and PATCH the Twilio phone number's voice webhook so calls reach
<ngrok-url>/twilio/voice without manual console clicks.

Polls http://127.0.0.1:4040/api/tunnels for the tunnel started by ngrok CLI.
If EMAIL_UPLOAD_BASE_URL is set, that tunnel is ignored (it's a separate feature).
"""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
NGROK_API = os.environ.get("NGROK_API_URL", "http://127.0.0.1:4040/api/tunnels")
TUNNEL_URL_FILE = Path("/tmp/voiceops/tunnel.url")


def _read_tunnel_url_file() -> str | None:
    if not TUNNEL_URL_FILE.is_file():
        return None
    url = TUNNEL_URL_FILE.read_text().strip().rstrip("/")
    return url if url.startswith("https://") else None


def _twilio_tunnel_url(email_url: str | None, timeout_s: float = 30.0) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            r = httpx.get(NGROK_API, timeout=2.0)
            r.raise_for_status()
            tunnels = r.json().get("tunnels", [])
            for t in tunnels:
                url = t.get("public_url", "").rstrip("/")
                if not url.startswith("https://"):
                    continue
                if email_url and url.rstrip("/") == email_url.rstrip("/"):
                    continue
                return url
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise RuntimeError(
        f"Twilio ngrok tunnel not found on {NGROK_API} within {timeout_s:.0f}s"
    )


def _pick_voice_tunnel(email_url: str | None) -> str:
    """Voice URL from tunnel file or ngrok API — never the email upload domain."""
    file_url = _read_tunnel_url_file()
    if file_url:
        if not email_url or file_url.rstrip("/") != email_url.rstrip("/"):
            return file_url
        # Same host as email tunnel — scan ngrok API for a different voice tunnel.
    return _twilio_tunnel_url(email_url=email_url)


def _write_env_public_url(url: str) -> None:
    text = ENV_PATH.read_text()
    new_line = f"PUBLIC_BASE_URL={url}"
    if re.search(r"(?m)^PUBLIC_BASE_URL=.*$", text):
        text = re.sub(r"(?m)^PUBLIC_BASE_URL=.*$", new_line, text, count=1)
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += new_line + "\n"
    ENV_PATH.write_text(text)
    print(f".env PUBLIC_BASE_URL -> {url}", flush=True)


def _resolve_phone_number_sid(sid: str, token: str) -> str | None:
    """Use TWILIO_PHONE_NUMBER_SID, or discover from account / TWILIO_PHONE_NUMBER."""
    pn_sid = os.environ.get("TWILIO_PHONE_NUMBER_SID", "").strip()
    if pn_sid:
        return pn_sid

    want = os.environ.get("TWILIO_PHONE_NUMBER", "").strip()
    api = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers.json"
    try:
        resp = httpx.get(api, auth=(sid, token), timeout=15.0)
        resp.raise_for_status()
        numbers = resp.json().get("incoming_phone_numbers", [])
    except httpx.HTTPError as exc:
        print(f"Could not list Twilio numbers: {exc}", file=sys.stderr, flush=True)
        return None

    if not numbers:
        print("No Twilio incoming numbers on this account", file=sys.stderr, flush=True)
        return None

    if want:
        for n in numbers:
            if n.get("phone_number") == want:
                found = n["sid"]
                print(
                    f"Resolved TWILIO_PHONE_NUMBER_SID={found} for {want}", flush=True
                )
                return found
        print(
            f"TWILIO_PHONE_NUMBER={want} not found on account; "
            f"have {[n.get('phone_number') for n in numbers]}",
            file=sys.stderr,
            flush=True,
        )
        return None

    if len(numbers) == 1:
        found = numbers[0]["sid"]
        print(
            f"Using sole incoming number {numbers[0].get('phone_number')} "
            f"(sid={found})",
            flush=True,
        )
        return found

    print(
        "Multiple Twilio numbers — set TWILIO_PHONE_NUMBER or "
        "TWILIO_PHONE_NUMBER_SID in .env:",
        file=sys.stderr,
        flush=True,
    )
    for n in numbers:
        print(
            f"  {n.get('phone_number')}  sid={n.get('sid')}",
            file=sys.stderr,
            flush=True,
        )
    return None


def _update_twilio(url: str) -> None:
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if not (sid and token):
        print(
            "skip Twilio webhook update: TWILIO_ACCOUNT_SID / "
            "TWILIO_AUTH_TOKEN not set",
            flush=True,
        )
        return

    pn_sid = _resolve_phone_number_sid(sid, token)
    if not pn_sid:
        raise SystemExit(
            "Twilio webhook NOT updated — set TWILIO_PHONE_NUMBER or "
            "TWILIO_PHONE_NUMBER_SID in .env"
        )
    voice_url = f"{url}/twilio/voice"
    api = (
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}"
        f"/IncomingPhoneNumbers/{pn_sid}.json"
    )
    try:
        resp = httpx.post(
            api,
            auth=(sid, token),
            data={"VoiceUrl": voice_url, "VoiceMethod": "POST"},
            timeout=15.0,
        )
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:300] if exc.response is not None else ""
        print(
            f"Twilio update failed: {exc.response.status_code} {body}",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1)
    print(f"Twilio VoiceUrl -> {voice_url}", flush=True)
    try:
        verify = httpx.get(api, auth=(sid, token), timeout=15.0)
        verify.raise_for_status()
        live = verify.json().get("voice_url", "")
        if live.rstrip("/") != voice_url.rstrip("/"):
            raise SystemExit(
                f"Twilio VoiceUrl verify failed: expected {voice_url}, got {live}"
            )
        print(f"Twilio VoiceUrl verified: {live}", flush=True)
    except httpx.HTTPError as exc:
        print(f"Twilio verify warning: {exc}", file=sys.stderr, flush=True)


def main() -> int:
    load_dotenv(ENV_PATH)
    email_url = os.environ.get("EMAIL_UPLOAD_BASE_URL", "").rstrip("/") or None
    try:
        url = _pick_voice_tunnel(email_url=email_url)
    except RuntimeError as exc:
        print(
            f"ERROR: {exc}\nStart the dev stack first: ./scripts/run_dev.sh start",
            file=sys.stderr,
            flush=True,
        )
        raise SystemExit(1) from exc
    _write_env_public_url(url)
    _update_twilio(url)
    return 0


if __name__ == "__main__":
    sys.exit(main())
