"""Tier 3: mobile-friendly photo upload page + handler."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse

from app.config import settings
from app.db import session
from app.models import ImageUpload

logger = logging.getLogger(__name__)

router = APIRouter(tags=["upload"])

MAX_BYTES = 5 * 1024 * 1024
ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _uploads_dir() -> Path:
    path = Path(settings.uploads_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


_UPLOAD_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Upload appliance photo — VoiceOps Support</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 420px; margin: 2rem auto; padding: 0 1rem; }}
    h1 {{ font-size: 1.25rem; }}
    input[type=file] {{ width: 100%; margin: 1rem 0; }}
    button {{ background: #003366; color: #fff; border: none; padding: 0.75rem 1.5rem;
              font-size: 1rem; border-radius: 6px; width: 100%; }}
    .note {{ color: #555; font-size: 0.9rem; }}
    .error {{ color: #b00020; }}
    .success {{ color: #006600; }}
  </style>
</head>
<body>
  <h1>Upload a photo of your appliance</h1>
  <p class="note">Take a clear photo showing the issue — error code, leak, or damage.
  You can stay on the phone with our agent while you upload.</p>
  {message}
  <form method="post" enctype="multipart/form-data">
    <input type="file" name="photo" accept="image/jpeg,image/png,image/webp" capture="environment" required>
    <button type="submit">Send photo</button>
  </form>
</body>
</html>
"""

_SUCCESS_PAGE = """\
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Photo received — VoiceOps Support</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 420px; margin: 2rem auto; padding: 0 1rem; }}
    h1 {{ font-size: 1.25rem; color: #006600; }}
  </style>
</head>
<body>
  <h1>Photo received — thank you!</h1>
  <p>Return to your phone call. Our agent will review the image and continue helping you.</p>
</body>
</html>
"""


def _normalize_token(raw: str) -> str:
    """Strip email-client junk and URL-encoding from path tokens."""
    return unquote(raw.strip().rstrip(".,;>"))


@router.get("/upload/{token}", response_class=HTMLResponse)
async def upload_form(token: str) -> HTMLResponse:
    token = _normalize_token(token)
    with session() as s:
        row = s.query(ImageUpload).filter(ImageUpload.token == token).one_or_none()
        if row is None:
            logger.warning("Upload link not found: token=%s...", token[:8])
            status = None
        else:
            status = row.status

    if status is None:
        return HTMLResponse(
            _UPLOAD_PAGE.format(
                message='<p class="error">This link is invalid or has expired.</p>'
            ),
            status_code=404,
        )
    if status == "complete":
        return HTMLResponse(_SUCCESS_PAGE)
    if status == "failed":
        return HTMLResponse(
            _UPLOAD_PAGE.format(
                message=(
                    '<p class="note">Previous upload did not save correctly. '
                    "Please try again with a clear photo.</p>"
                )
            )
        )
    return HTMLResponse(_UPLOAD_PAGE.format(message=""))


@router.post("/upload/{token}", response_class=HTMLResponse)
async def upload_photo(token: str, photo: UploadFile = File(...)) -> HTMLResponse:
    token = _normalize_token(token)
    with session() as s:
        row = s.query(ImageUpload).filter(ImageUpload.token == token).one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="Invalid upload link")
        if row.status == "complete":
            return HTMLResponse(_SUCCESS_PAGE)

    content_type = (photo.content_type or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_TYPES:
        return HTMLResponse(
            _UPLOAD_PAGE.format(
                message=(
                    '<p class="error">Please upload a JPEG, PNG, or WebP image.</p>'
                )
            ),
            status_code=400,
        )

    data = await photo.read()
    if len(data) > MAX_BYTES:
        return HTMLResponse(
            _UPLOAD_PAGE.format(
                message='<p class="error">Image is too large (max 5 MB).</p>'
            ),
            status_code=400,
        )

    ext = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[
        content_type
    ]
    filename = f"{uuid.uuid4().hex}{ext}"
    dest = _uploads_dir() / filename
    dest.write_bytes(data)

    now = datetime.now(timezone.utc)
    try:
        with session() as s:
            db_row = s.query(ImageUpload).filter(ImageUpload.token == token).one()
            db_row.image_path = str(dest)
            db_row.status = "complete"
            db_row.uploaded_at = now
    except Exception:
        logger.exception("Failed to save upload for token=%s", token[:8])
        dest.unlink(missing_ok=True)
        return HTMLResponse(
            _UPLOAD_PAGE.format(
                message=(
                    '<p class="error">We could not save your photo. '
                    "Please try again or continue on the phone call.</p>"
                )
            ),
            status_code=500,
        )

    return HTMLResponse(_SUCCESS_PAGE)
