"""Start the ngrok tunnel Twilio uses for voice ONLY.

Prefer scripts/start_dev_tunnels.py (voice + email). This script is kept for
compatibility — it never uses NGROK_EMAIL_DOMAIN.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv
from pyngrok import conf, ngrok

TUNNEL_URL_FILE = Path("/tmp/voiceops/tunnel.url")
NGROK_API = "http://127.0.0.1:4040/api/tunnels"


def _dev_token() -> str:
    return os.environ.get("VOICEOPS_DEV_TOKEN", "").strip()


def _fetch_token(base_url: str, timeout: float = 5.0) -> str | None:
    url = f"{base_url.rstrip('/')}/dev/whoami"
    req = urllib.request.Request(
        url,
        headers={"ngrok-skip-browser-warning": "true"},
    )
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


def _discover_local_tunnel(port: int) -> str | None:
    try:
        with urllib.request.urlopen(NGROK_API, timeout=2) as resp:
            data = json.load(resp)
    except (urllib.error.URLError, json.JSONDecodeError, TimeoutError):
        return None

    port_s = str(port)
    for tunnel in data.get("tunnels", []):
        addr = str(tunnel.get("config", {}).get("addr", ""))
        if not (addr.endswith(f":{port_s}") or addr == port_s):
            continue
        url = tunnel.get("public_url", "").rstrip("/")
        if url.startswith("https://"):
            return url
    return None


def _write_tunnel_url(url: str) -> None:
    TUNNEL_URL_FILE.parent.mkdir(parents=True, exist_ok=True)
    TUNNEL_URL_FILE.write_text(url.rstrip("/") + "\n")


def _connect(port: int, domain: str | None, *, pooling: bool) -> str:
    kwargs: dict = {"bind_tls": True}
    if domain:
        kwargs["domain"] = domain
    if pooling:
        kwargs["pooling_enabled"] = True
    tunnel = ngrok.connect(port, **kwargs)
    return tunnel.public_url.rstrip("/")


def _try_connect(port: int, domain: str | None) -> str:
    attempts: list[tuple[str, dict]] = []
    if domain:
        attempts.append(
            (
                f"reserved domain {domain} (pooling)",
                {"domain": domain, "pooling": True},
            )
        )
        attempts.append(
            (
                f"reserved domain {domain}",
                {"domain": domain, "pooling": False},
            )
        )
    attempts.append(("dynamic URL", {"domain": None, "pooling": False}))

    last_exc: Exception | None = None
    for label, opts in attempts:
        try:
            print(f"Trying ngrok connect: {label}", flush=True)
            return _connect(
                port,
                opts["domain"],
                pooling=opts["pooling"],
            )
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            if "already online" in msg.lower() or "ERR_NGROK_334" in msg:
                print(f"  {label} unavailable (domain in use elsewhere)", flush=True)
                continue
            raise
    assert last_exc is not None
    raise last_exc


def main() -> int:
    load_dotenv(".env")
    port = int(os.environ.get("PORT", "8000"))
    token = (
        os.environ.get("NGROK_PUBLIC_AUTHTOKEN", "").strip()
        or os.environ.get("NGROK_AUTHTOKEN", "").strip()
    )
    if not token:
        print("NGROK_PUBLIC_AUTHTOKEN (or NGROK_AUTHTOKEN) is not set", file=sys.stderr)
        return 1

    # Voice only — email uses NGROK_EMAIL_DOMAIN via start_dev_tunnels.py
    domain = os.environ.get("NGROK_PUBLIC_DOMAIN", "").strip() or None

    if domain:
        public = f"https://{domain.removeprefix('https://').removeprefix('http://').rstrip('/')}"
        if _tunnel_points_here(public, port):
            print(f"Reusing ngrok domain already pointing here: {public}", flush=True)
            _write_tunnel_url(public)
            while True:
                time.sleep(60)

    existing = _discover_local_tunnel(port)
    if existing and _tunnel_points_here(existing, port):
        print(f"Reusing local ngrok tunnel: {existing}", flush=True)
        _write_tunnel_url(existing)
        while True:
            time.sleep(60)

    try:
        ngrok.kill()
    except Exception:
        pass

    conf.get_default().auth_token = token

    try:
        url = _try_connect(port, domain)
    except Exception as exc:
        msg = str(exc)
        if "already online" in msg.lower() or "ERR_NGROK_334" in msg:
            print(
                "\nERROR: ngrok domain is held by another session (another laptop, "
                "IDE terminal, or scripts/ngrok_tunnels.py).\n"
                "Fix:\n"
                "  1. On every machine: pkill -f ngrok; "
                'python3 -c "from pyngrok import ngrok; ngrok.kill()"\n'
                "  2. Wait ~30s, then: ./scripts/run_dev.sh start\n"
                "  3. Or use a separate ngrok account/token for voice "
                "(NGROK_PUBLIC_AUTHTOKEN) with a dynamic URL\n",
                file=sys.stderr,
                flush=True,
            )
        raise

    _write_tunnel_url(url)
    print(f"ngrok voice tunnel: {url}", flush=True)

    while True:
        time.sleep(60)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(0)
