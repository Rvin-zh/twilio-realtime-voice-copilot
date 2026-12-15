"""Send upload-link emails via Resend."""

from __future__ import annotations

import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)


def send_upload_link_email(*, to_email: str, upload_url: str) -> None:
    """Send a mobile-friendly upload link. Raises on API failure."""
    if not settings.resend_api_key:
        raise RuntimeError("RESEND_API_KEY is not configured")

    html = f"""\
<p>Hi — thanks for calling VoiceOps Support.</p>
<p>Tap the link below on your phone to upload a photo of your appliance.
We'll use it to help diagnose the issue.</p>
<p><a href="{upload_url}">{upload_url}</a></p>
<p>You can keep talking with our agent on the phone while you upload.</p>
<p>— VoiceOps Support</p>
"""

    response = httpx.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {settings.resend_api_key}",
            "Content-Type": "application/json",
        },
        json={
            "from": settings.resend_from_email,
            "to": [to_email],
            "subject": "Upload a photo of your appliance — VoiceOps Support",
            "html": html,
        },
        timeout=15.0,
    )
    if response.status_code >= 400:
        logger.error("Resend API error %s: %s", response.status_code, response.text)
        response.raise_for_status()
    logger.info("Upload link email sent to %s (Resend %s)", to_email, response.status_code)
