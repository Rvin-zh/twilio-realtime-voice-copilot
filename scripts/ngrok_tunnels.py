"""Start ngrok tunnel(s) for local dev — Twilio (public) and email upload links."""

from __future__ import annotations

import os
import sys
import time

from dotenv import load_dotenv
from pyngrok import conf, ngrok


def _token(name: str, fallback: str | None = None) -> str:
    value = os.environ.get(name, "").strip()
    if value:
        return value
    if fallback:
        fb = os.environ.get(fallback, "").strip()
        if fb:
            return fb
    raise RuntimeError(f"{name} is not set (or set {fallback} as fallback)")


def _connect(port: int, *, auth_token: str, domain: str | None, label: str) -> str:
    conf.get_default().auth_token = auth_token
    kwargs: dict = {"bind_tls": True}
    if domain:
        kwargs["domain"] = domain
    tunnel = ngrok.connect(port, **kwargs)
    url = tunnel.public_url.rstrip("/")
    print(f"ngrok {label}: {url}", flush=True)
    return url


def main() -> int:
    load_dotenv(".env")
    port = int(os.environ.get("PORT", "8000"))

    public_token = _token("NGROK_PUBLIC_AUTHTOKEN", "NGROK_AUTHTOKEN")
    email_token = os.environ.get("NGROK_EMAIL_AUTHTOKEN", "").strip() or public_token

    public_domain = os.environ.get("NGROK_PUBLIC_DOMAIN", "").strip() or None
    email_domain = os.environ.get("NGROK_EMAIL_DOMAIN", "").strip() or None

    if not public_domain and not email_domain:
        _connect(port, auth_token=public_token, domain=None, label="public (dynamic)")
    else:
        if public_domain:
            _connect(
                port,
                auth_token=public_token,
                domain=public_domain,
                label="public (Twilio)",
            )
        elif email_domain:
            # Public URL not reserved — one dynamic tunnel for Twilio.
            _connect(
                port, auth_token=public_token, domain=None, label="public (dynamic)"
            )

        if email_domain and email_domain != public_domain:
            _connect(
                port,
                auth_token=email_token,
                domain=email_domain,
                label="email (upload links)",
            )
        elif email_domain and email_domain == public_domain:
            print(
                "ngrok email: same domain as public — one tunnel serves both",
                flush=True,
            )

    while True:
        time.sleep(60)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
    except Exception as exc:
        print(f"ngrok failed: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(1)
