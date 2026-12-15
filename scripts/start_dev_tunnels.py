"""Start both ngrok tunnels for local dev — voice (Twilio) and email (upload links).

Voice  → PUBLIC_BASE_URL     (dynamic URL, or NGROK_PUBLIC_DOMAIN if set)
Email  → EMAIL_UPLOAD_BASE_URL (NGROK_EMAIL_DOMAIN — stable link in emails)

Both forward to the same localhost:PORT (uvicorn). Do NOT use the email domain
for Twilio voice — they must stay separate.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv
from pyngrok import conf, ngrok

ENV_PATH = Path(".env")
VOICE_URL_FILE = Path("/tmp/voiceops/tunnel.url")
EMAIL_URL_FILE = Path("/tmp/voiceops/email_tunnel.url")
NGROK_API = "http://127.0.0.1:4040/api/tunnels"


def _clean_domain(raw: str) -> str:
    d = raw.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    return d.split("/")[0]


def _dev_token() -> str:
    return os.environ.get("VOICEOPS_DEV_TOKEN", "").strip()


def _fetch_token(base_url: str, timeout: float = 5.0) -> str | None:
    url = f"{base_url.rstrip('/')}/dev/whoami"
    req = urllib.request.Request(url, headers={"ngrok-skip-browser-warning": "true"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
            return str(data.get("token") or "")
    except (urllib.error.URLError, json.JSONDecodeError, TimeoutError):
        return None


def _tunnel_points_here(public_url: str, port: int) -> bool:
    token = _dev_token()
    if not token:
        return False
    local = _fetch_token(f"http://127.0.0.1:{port}", timeout=2.0)
    public = _fetch_token(public_url, timeout=5.0)
    return bool(local and public and local == public == token)


def _write_env_key(key: str, url: str) -> None:
    if not ENV_PATH.is_file():
        return
    text = ENV_PATH.read_text()
    line = f"{key}={url.rstrip('/')}"
    if re.search(rf"(?m)^{re.escape(key)}=.*$", text):
        text = re.sub(rf"(?m)^{re.escape(key)}=.*$", line, text, count=1)
    else:
        if text and not text.endswith("\n"):
            text += "\n"
        text += line + "\n"
    ENV_PATH.write_text(text)
    print(f".env {key} -> {url.rstrip('/')}", flush=True)


def _write_file(path: Path, url: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(url.rstrip("/") + "\n")


def _connect(port: int, domain: str | None, *, pooling: bool = False) -> str:
    kwargs: dict = {"bind_tls": True}
    if domain:
        kwargs["domain"] = domain
    if pooling:
        kwargs["pooling_enabled"] = True
    tunnel = ngrok.connect(port, **kwargs)
    return tunnel.public_url.rstrip("/")


def _try_connect(port: int, domain: str | None, label: str) -> str:
    attempts: list[tuple[str, str | None, bool]] = []
    if domain:
        attempts.append((f"{label} domain {domain} (pooling)", domain, True))
        attempts.append((f"{label} domain {domain}", domain, False))
    attempts.append((f"{label} dynamic URL", None, False))

    last_exc: Exception | None = None
    for desc, dom, pooling in attempts:
        try:
            print(f"Trying ngrok: {desc}", flush=True)
            return _connect(port, dom, pooling=pooling)
        except Exception as exc:
            last_exc = exc
            if "already online" in str(exc).lower() or "ERR_NGROK_334" in str(exc):
                print(f"  {desc} unavailable", flush=True)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def _reuse_or_connect(
    port: int,
    *,
    domain: str | None,
    env_url: str | None,
    label: str,
) -> str:
    if domain:
        public = f"https://{_clean_domain(domain)}"
        if _tunnel_points_here(public, port):
            print(f"Reusing {label} tunnel already pointing here: {public}", flush=True)
            return public
    if (
        env_url
        and env_url.startswith("https://")
        and _tunnel_points_here(env_url, port)
    ):
        print(f"Reusing {label} tunnel from .env: {env_url}", flush=True)
        return env_url.rstrip("/")
    return _try_connect(port, _clean_domain(domain) if domain else None, label)


def main() -> int:
    load_dotenv(".env")
    port = int(os.environ.get("PORT", "8000"))

    public_token = (
        os.environ.get("NGROK_PUBLIC_AUTHTOKEN", "").strip()
        or os.environ.get("NGROK_AUTHTOKEN", "").strip()
    )
    if not public_token:
        print("NGROK_PUBLIC_AUTHTOKEN (or NGROK_AUTHTOKEN) is not set", file=sys.stderr)
        return 1

    voice_domain = os.environ.get("NGROK_PUBLIC_DOMAIN", "").strip() or None
    email_domain = os.environ.get("NGROK_EMAIL_DOMAIN", "").strip() or None
    email_token = os.environ.get("NGROK_EMAIL_AUTHTOKEN", "").strip() or public_token

    if (
        voice_domain
        and email_domain
        and _clean_domain(voice_domain) == _clean_domain(email_domain)
    ):
        print(
            "WARN: NGROK_PUBLIC_DOMAIN and NGROK_EMAIL_DOMAIN are the same — "
            "use a dynamic voice URL + separate email domain instead.",
            flush=True,
        )
        voice_domain = None

    # --- voice tunnel (Twilio) ---
    conf.get_default().auth_token = public_token
    voice_url = _reuse_or_connect(
        port,
        domain=voice_domain,
        env_url=os.environ.get("PUBLIC_BASE_URL", "").strip() or None,
        label="voice",
    )
    _write_file(VOICE_URL_FILE, voice_url)
    _write_env_key("PUBLIC_BASE_URL", voice_url)
    print(f"ngrok voice (Twilio): {voice_url}", flush=True)

    # --- email tunnel (upload links in Resend emails) ---
    if email_domain:
        if email_token != public_token:
            conf.get_default().auth_token = email_token
        email_url = _reuse_or_connect(
            port,
            domain=email_domain,
            env_url=os.environ.get("EMAIL_UPLOAD_BASE_URL", "").strip() or None,
            label="email",
        )
        _write_file(EMAIL_URL_FILE, email_url)
        _write_env_key("EMAIL_UPLOAD_BASE_URL", email_url)
        print(f"ngrok email (upload links): {email_url}", flush=True)
    else:
        print(
            "No NGROK_EMAIL_DOMAIN — EMAIL_UPLOAD_BASE_URL unchanged "
            "(set NGROK_EMAIL_DOMAIN for Tier 3 photo upload emails)",
            flush=True,
        )

    while True:
        time.sleep(60)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
