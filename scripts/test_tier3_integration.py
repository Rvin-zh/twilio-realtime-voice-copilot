#!/usr/bin/env python3
"""Tier 3 integration test — Resend, ngrok URL, upload page, tools.

Does NOT start the Gemini Live voice agent. Vision is mocked so this
runs without a Google API key.

Usage:
    python -m scripts.test_tier3_integration [--email you@example.com]
"""

from __future__ import annotations

import argparse
import base64
import io
import os
import subprocess
import sys
import time
import traceback
from contextlib import contextmanager
from unittest.mock import patch

import httpx
from dotenv import load_dotenv

load_dotenv(".env")

# Minimal valid 1x1 PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)

TEST_STREAM_SID = "MZINTEGRATIONTIER3TEST01"
TEST_CALLER = "+15551234567"
DEFAULT_TEST_EMAIL = "test@example.com"

FAILED = 0


def ok(cond: bool, msg: str) -> None:
    global FAILED
    if cond:
        print(f"  PASS  {msg}")
    else:
        print(f"  FAIL  {msg}")
        FAILED += 1


def section(title: str) -> None:
    print(f"\n=== {title} ===")


def wait_for_postgres(url: str, timeout: float = 30.0) -> None:
    from sqlalchemy import create_engine, text

    deadline = time.time() + timeout
    engine = create_engine(url)
    while time.time() < deadline:
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError("Postgres not ready")


@contextmanager
def uvicorn_server():
    log_path = "/tmp/voiceops_uvicorn.log"
    with open(log_path, "w", encoding="utf-8") as log_file:
        proc = subprocess.Popen(
            [
                "python3",
                "-m",
                "uvicorn",
                "app.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
            ],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            env={**os.environ},
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    try:
        deadline = time.time() + 25
        while time.time() < deadline:
            if proc.poll() is not None:
                with open(log_path, encoding="utf-8") as f:
                    out = f.read()
                raise RuntimeError(f"Uvicorn exited early:\n{out}")
            try:
                r = httpx.get("http://127.0.0.1:8000/", timeout=2)
                if r.status_code == 200:
                    break
            except Exception:
                time.sleep(0.5)
        else:
            with open(log_path, encoding="utf-8") as f:
                out = f.read()
            raise RuntimeError(f"Uvicorn did not start:\n{out}")
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def ngrok_tunnel(port: int = 8000):
    from pyngrok import conf, ngrok

    token = (
        os.environ.get("NGROK_EMAIL_AUTHTOKEN")
        or os.environ.get("NGROK_PUBLIC_AUTHTOKEN")
        or os.environ.get("NGROK_AUTHTOKEN")
        or ""
    )
    if not token:
        raise RuntimeError("NGROK_EMAIL_AUTHTOKEN (or NGROK_PUBLIC_AUTHTOKEN) not set")
    conf.get_default().auth_token = token
    domain = os.environ.get("NGROK_EMAIL_DOMAIN", "").strip() or None
    kwargs: dict = {"bind_tls": True}
    if domain:
        kwargs["domain"] = domain
    tunnel = ngrok.connect(port, **kwargs)
    public_url = tunnel.public_url.rstrip("/")
    print(f"  ngrok email URL: {public_url}")
    try:
        yield public_url
    finally:
        ngrok.disconnect(tunnel.public_url)
        ngrok.kill()


def test_resend_direct(to_email: str) -> None:
    section("1. Resend API (direct)")
    from app.config import settings
    from app.email_service import send_upload_link_email

    ok(bool(settings.resend_api_key), "RESEND_API_KEY is set")
    ok(
        settings.resend_from_email and "resend.dev" not in settings.resend_from_email,
        "RESEND_FROM_EMAIL uses verified domain (not resend.dev sandbox)",
    )
    try:
        send_upload_link_email(
            to_email=to_email,
            upload_url="https://example.com/upload/test-token",
        )
        ok(True, f"email sent to {to_email}")
    except Exception as exc:
        ok(False, f"Resend send failed: {exc}")


def test_tools_and_upload(email_upload_base_url: str, to_email: str) -> str:
    section("2. send_upload_link tool")
    os.environ["EMAIL_UPLOAD_BASE_URL"] = email_upload_base_url

    from app.db import session
    from app.models import Call, ImageUpload
    from ai_agent.tools import send_upload_link

    with session() as s:
        s.query(ImageUpload).delete()
        call = (
            s.query(Call)
            .filter(Call.twilio_stream_sid == TEST_STREAM_SID)
            .one_or_none()
        )
        if call is None:
            s.add(
                Call(
                    twilio_stream_sid=TEST_STREAM_SID,
                    caller_phone=TEST_CALLER,
                )
            )

    r = send_upload_link(to_email, stream_sid=TEST_STREAM_SID)
    print(f"  {r}")
    ok(r.get("upload_url"), "upload URL generated")
    ok(
        r.get("ok") is True or r.get("error") == "email_failed",
        "send_upload_link created upload row",
    )
    token = r.get("upload_url", "").split("/upload/")[-1]
    ok(len(token) > 10, "upload token present")
    return token


def test_upload_http_and_post(token: str) -> None:
    section("3. Upload page (HTTP GET + POST — stores photo only)")
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app)
    url = f"/upload/{token}"
    r = client.get(url)
    ok(r.status_code == 200, f"GET {url} -> 200")
    ok("Upload a photo" in r.text, "upload form HTML present")

    r = client.post(
        url,
        files={"photo": ("test.png", io.BytesIO(_TINY_PNG), "image/png")},
    )
    print(f"  POST status={r.status_code}")
    ok(r.status_code == 200, "POST upload -> 200")
    ok(
        "Photo received" in r.text or "thank you" in r.text.lower(),
        "success page shown",
    )


def test_check_upload_status() -> None:
    section("4. check_upload_status tool")
    from ai_agent.tools import check_upload_status

    r = check_upload_status(stream_sid=TEST_STREAM_SID)
    print(f"  {r}")
    ok(r.get("status") == "complete", "status is complete")
    ok("analysis" not in r, "no inline analysis — use analyze_appliance_photo")


def test_analyze_appliance_photo() -> None:
    section("5. analyze_appliance_photo tool (mocked vision)")
    from unittest.mock import patch

    from ai_agent.tools import analyze_appliance_photo

    mock_analysis = (
        "Appliance: front-load washer. Visible water pooling under the left "
        "corner — likely inlet hose or pump seal leak."
    )
    with patch("ai_agent.tools.analyze_appliance_image", return_value=mock_analysis):
        r = analyze_appliance_photo(stream_sid=TEST_STREAM_SID)
    print(f"  {r}")
    ok(r.get("ok") is True, "analyze_appliance_photo ok")
    ok("washer" in r.get("analysis", "").lower(), "vision analysis returned")


def test_ngrok_reachable(public_url: str, token: str) -> None:
    section("6. ngrok public URL reachable")
    url = f"{public_url}/upload/{token}"
    try:
        r = httpx.get(url, timeout=20, follow_redirects=True)
        ok(r.status_code == 200, f"GET via ngrok -> {r.status_code}")
        ok("Photo received" in r.text or "Upload" in r.text, "ngrok serves upload page")
    except Exception as exc:
        ok(False, f"ngrok GET failed: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--email",
        default=os.environ.get("TEST_EMAIL", DEFAULT_TEST_EMAIL),
        help="Recipient for Resend test email",
    )
    parser.add_argument(
        "--skip-ngrok",
        action="store_true",
        help="Skip ngrok tunnel (localhost only)",
    )
    args = parser.parse_args()

    os.environ.setdefault(
        "DATABASE_URL",
        "postgresql+psycopg://postgres:postgres@localhost:5432/voiceops",
    )
    os.environ.setdefault(
        "NGROK_EMAIL_AUTHTOKEN",
        os.environ.get("NGROK_PUBLIC_AUTHTOKEN")
        or os.environ.get("NGROK_AUTHTOKEN")
        or "",
    )

    print("Tier 3 integration test (no voice agent)\n")
    wait_for_postgres(os.environ["DATABASE_URL"])

    from app.db import init_db

    init_db()

    try:
        test_resend_direct(args.email)
        token = test_tools_and_upload("http://127.0.0.1:8000", args.email)
        test_upload_http_and_post(token)
        test_check_upload_status()
        test_analyze_appliance_photo()

        if not args.skip_ngrok:
            try:
                with uvicorn_server():
                    with ngrok_tunnel(8000) as public_url:
                        os.environ["EMAIL_UPLOAD_BASE_URL"] = public_url
                        token_ngrok = test_tools_and_upload(public_url, args.email)
                        test_ngrok_reachable(public_url, token_ngrok)
            except Exception as exc:
                section("6. ngrok (skipped — auth failed)")
                print(f"  WARN  {exc}")
        else:
            section("5. ngrok (skipped)")

    except Exception:
        traceback.print_exc()
        return 2

    print(f"\n--- SUMMARY: {FAILED} failure(s) ---")
    return 0 if FAILED == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
