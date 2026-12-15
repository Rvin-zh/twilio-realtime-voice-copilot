#!/usr/bin/env python3
"""Diagnose Twilio voice webhook + Media Stream wiring.

Run from repo root:  python3 scripts/debug_twilio.py
"""

from __future__ import annotations

import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def _auth() -> tuple[str, str]:
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    if not sid or not token:
        print("ERROR: TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN not set in .env")
        sys.exit(1)
    return sid, token


def _host(url: str) -> str:
    return url.split("//", 1)[-1].split("/")[0]


def main() -> int:
    sid, token = _auth()
    auth = (sid, token)
    pn_sid = os.environ.get("TWILIO_PHONE_NUMBER_SID", "").strip()
    public_env = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")

    print("\n=== URL roles ===")
    print("  PUBLIC_BASE_URL      → Twilio voice webhook (changes if dynamic ngrok)")
    print(
        "  EMAIL_UPLOAD_BASE_URL → photo upload links in emails (stable reserved domain)"
    )
    email_env = os.environ.get("EMAIL_UPLOAD_BASE_URL", "").strip().rstrip("/")
    if email_env and public_env and _host(email_env) == _host(public_env):
        print("\nWARN: PUBLIC_BASE_URL and EMAIL_UPLOAD_BASE_URL use the same host.")
        print(
            "  Use a dynamic/reserved voice URL + separate NGROK_EMAIL_DOMAIN for uploads."
        )

    print("\n=== Twilio voice debug ===\n")

    if not pn_sid:
        print("WARN: TWILIO_PHONE_NUMBER_SID not set")
    else:
        r = httpx.get(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}/IncomingPhoneNumbers/{pn_sid}.json",
            auth=auth,
            timeout=15,
        )
        r.raise_for_status()
        pn = r.json()
        voice_url = pn.get("voice_url", "").rstrip("/")
        phone = pn.get("phone_number", "?")
        print(f"Number:     {phone}")
        print(f"VoiceUrl:   {voice_url}")
        print(f"VoiceMethod:{pn.get('voice_method')}")
        if public_env and voice_url.rstrip("/") != f"{public_env}/twilio/voice".rstrip(
            "/"
        ):
            print(f"\nMISMATCH: .env PUBLIC_BASE_URL={public_env}")
            print(f"          Twilio VoiceUrl host={_host(voice_url)}")
            print("  Fix: ./scripts/run_dev.sh start   (updates Twilio + .env)")
        else:
            print(f"\nOK: VoiceUrl matches PUBLIC_BASE_URL ({_host(voice_url)})")

        # POST webhook the way Twilio does (no ngrok browser header)
        print(f"\n--- POST {voice_url} ---")
        try:
            wr = httpx.post(
                voice_url,
                data={"From": "+15551234567", "CallSid": "CA_debug_test", "To": phone},
                timeout=15,
            )
        except httpx.HTTPError as exc:
            print(f"FAIL: webhook unreachable — {exc}")
            print("  Twilio cannot reach your app. Start uvicorn + ngrok first.")
            return 1

        print(f"HTTP {wr.status_code}  Content-Type: {wr.headers.get('content-type')}")
        body = wr.text.strip()
        if wr.status_code != 200:
            print(f"FAIL: expected 200, got {wr.status_code}")
            print(body[:400])
            return 1
        if "text/html" in (wr.headers.get("content-type") or "").lower():
            print("FAIL: webhook returned HTML (ngrok offline page?) not TwiML")
            print(body[:400])
            return 1
        if "<Response" not in body:
            print("FAIL: response is not TwiML")
            print(body[:400])
            return 1

        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            print(f"FAIL: invalid TwiML XML — {exc}")
            return 1

        say = root.find(".//Say")
        stream = root.find(".//Stream")
        wss = (stream.get("url") if stream is not None else "") or ""
        voice_host = _host(voice_url)
        wss_host = _host(wss.replace("wss://", "https://").replace("ws://", "http://"))

        print("TwiML OK")
        if say is not None and say.text:
            print(f"  Say: {say.text.strip()[:80]}...")
        print(f"  Stream: {wss}")

        if voice_host != wss_host:
            print(f"\nFAIL: WebSocket host ({wss_host}) != webhook host ({voice_host})")
            print(
                "  Twilio will connect the call but media stream goes to wrong/dead host."
            )
            print(
                "  Ensure PUBLIC_BASE_URL in .env matches Twilio VoiceUrl host "
                "(run ./scripts/run_dev.sh start)."
            )
            return 1
        print(f"\nOK: Stream WSS host matches webhook host ({voice_host})")

        if not wss.startswith("wss://"):
            print("WARN: Stream URL should use wss:// for Twilio Media Streams")

    # Recent calls
    print("\n--- Recent inbound calls ---")
    r2 = httpx.get(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json?PageSize=3",
        auth=auth,
        timeout=15,
    )
    calls = [c for c in r2.json().get("calls", []) if c.get("direction") == "inbound"]
    if not calls:
        print("  (none)")
    for c in calls:
        dur = c.get("duration") or "0"
        print(
            f"  {c.get('start_time')}  {c.get('status'):10}  {dur:>4}s  "
            f"from={c.get('from')}  sid={c.get('sid')}"
        )
        notes = (
            httpx.get(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls/{c['sid']}/Notifications.json",
                auth=auth,
                timeout=15,
            )
            .json()
            .get("notifications", [])
        )
        for n in notes:
            print(f"    ERROR {n.get('error_code')}: {n.get('message_text')}")

    acc = httpx.get(
        f"https://api.twilio.com/2010-04-01/Accounts/{sid}.json", auth=auth, timeout=15
    ).json()
    if acc.get("type") == "Trial":
        print(
            "\nNOTE: Trial account — outbound caller ID restrictions apply; inbound should work."
        )

    print("\nIf webhook OK but calls are silent:")
    print("  1. ./scripts/run_dev.sh status  — local uvicorn must be UP")
    print("  2. Tail logs during a call:  tail -f /tmp/voiceops/uvicorn.log")
    print(
        "  3. Look for: twilio/voice, Twilio stream connected, OpenAI Realtime connected"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
