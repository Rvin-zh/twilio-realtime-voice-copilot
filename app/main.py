import asyncio
import base64
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from ai_agent.openai_realtime import OpenAIRealtimeSession
from app.config import settings
from app.db import init_db, session as db_session
from app.models import Call
from app.upload_routes import router as upload_router


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
logger = logging.getLogger("voiceops")

import os

_openai_key = settings.openai_api_key
if _openai_key and not os.environ.get("OPENAI_API_KEY"):
    os.environ["OPENAI_API_KEY"] = _openai_key


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("DB initialized + seeded if empty")
    yield


app = FastAPI(title="VoiceOps Support Voice Agent", lifespan=lifespan)
app.include_router(upload_router)


def _stream_host(raw: str) -> str:
    host = raw.strip()
    for prefix in ("https://", "http://", "wss://", "ws://"):
        if host.startswith(prefix):
            host = host[len(prefix) :]
            break
    return host.rstrip("/")


def _public_stream_host() -> str:
    return _stream_host(os.environ.get("PUBLIC_BASE_URL") or settings.public_base_url)


def _xml_attr(value: str) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


@app.get("/")
async def health() -> dict:
    return {"status": "ok"}


@app.get("/dev/whoami")
async def dev_whoami() -> dict:
    """Dev-only token so run_dev can verify ngrok points at this process."""
    return {"token": os.environ.get("VOICEOPS_DEV_TOKEN", "")}


# 20ms of µ-law silence at 8kHz. Sent on the Twilio stream during stretches
# when neither side is talking, so the carrier sees a continuous media flow
# and doesn't decide the channel is dead and drop the call.
_KEEPALIVE_SILENT_FRAME = b"\xff" * 160


@dataclass
class _StreamActivity:
    """Shared timestamps the keep-alive pump reads to decide when to chirp."""

    last_inbound: float = field(default=0.0)  # last twilio→gemini frame
    last_outbound: float = field(default=0.0)  # last gemini→twilio chunk

    def mark_inbound(self) -> None:
        self.last_inbound = asyncio.get_event_loop().time()

    def mark_outbound(self) -> None:
        self.last_outbound = asyncio.get_event_loop().time()


async def _hangup_twilio_call(call_sid: str) -> None:
    """Terminate a Twilio call via REST API.

    Closing the Media Stream WebSocket from our side does NOT hang up the
    call — it just severs the media pipe. We have to POST Status=completed
    to the Calls resource for the caller's phone to actually drop.

    Best-effort: logs and returns on any failure. The WS close in the
    caller path will at least stop our audio pumping either way.
    """
    if not call_sid or call_sid == "unknown":
        logger.warning("hangup: no call_sid available; skipping REST hangup")
        return
    if not settings.twilio_account_sid or not settings.twilio_auth_token:
        logger.warning(
            "hangup: Twilio credentials not set; can't hang up call %s",
            call_sid,
        )
        return
    url = (
        f"https://api.twilio.com/2010-04-01/Accounts/"
        f"{settings.twilio_account_sid}/Calls/{call_sid}.json"
    )
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.post(
                url,
                data={"Status": "completed"},
                auth=(settings.twilio_account_sid, settings.twilio_auth_token),
            )
            resp.raise_for_status()
            logger.info("Twilio call %s hung up via REST", call_sid)
    except Exception:
        logger.exception("hangup: REST call failed for %s", call_sid)


@app.post("/twilio/voice")
async def twilio_voice(request: Request) -> Response:
    form = await request.form()
    caller_phone = form.get("From", "unknown")
    call_sid = form.get("CallSid", "unknown")
    caller_phone_xml = _xml_attr(caller_phone)
    host = _public_stream_host()
    if not host:
        logger.error(
            "twilio/voice: PUBLIC_BASE_URL is not set (CallSid=%s)", call_sid
        )
        twiml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            '<Say voice="Polly.Joanna">'
            "Our system is temporarily unavailable. Please try again later."
            "</Say>"
            "</Response>"
        )
        return Response(content=twiml, media_type="application/xml")
    logger.info(
        "twilio/voice: CallSid=%s caller=%s stream_host=%s",
        call_sid,
        caller_phone,
        host,
    )
    twiml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        '<Say voice="Polly.Joanna">'
        "Thank you for calling VoiceOps Support. "
        "Please hold while I connect you with our virtual assistant."
        "</Say>"
        "<Connect>"
        f'<Stream url="wss://{host}/twilio/stream">'
        f'<Parameter name="caller_phone" value="{caller_phone_xml}"/>'
        "</Stream>"
        "</Connect>"
        "</Response>"
    )
    return Response(content=twiml, media_type="application/xml")


@app.websocket("/twilio/stream")
async def twilio_stream(websocket: WebSocket) -> None:
    """Bridge Twilio Media Streams <-> OpenAI Realtime (g711_ulaw pass-through)."""
    await websocket.accept()
    logger.info("Twilio stream connected")

    stream_sid: str | None = None
    call_sid: str = "unknown"
    caller_phone: str = "unknown"

    # Wait for Twilio's `start` event (it carries the streamSid, callSid, and
    # our caller_phone custom parameter). callSid is what we need for the
    # REST hangup — streamSid only identifies the media stream, not the call.
    #
    # Twilio sometimes accepts the WS and drops it without sending `start`
    # (observed as WebSocketDisconnect code 1006 = abnormal close). Treat
    # that as a clean exit — there's no media stream to bridge, no call to
    # hang up, just log and return rather than crashing with a stack trace.
    try:
        while stream_sid is None:
            msg = json.loads(await websocket.receive_text())
            if msg.get("event") == "start":
                stream_sid = msg["start"]["streamSid"]
                call_sid = msg["start"].get("callSid", "unknown")
                params = msg["start"].get("customParameters") or {}
                caller_phone = params.get("caller_phone", "unknown")
                logger.info(
                    "Stream started: sid=%s call_sid=%s caller_phone=%s",
                    stream_sid,
                    call_sid,
                    caller_phone,
                )
            elif msg.get("event") == "stop":
                logger.info("Stream stopped before start; closing")
                return
    except WebSocketDisconnect as e:
        logger.info(
            "Twilio disconnected before sending `start` (code=%s); "
            "no media stream to bridge",
            getattr(e, "code", "?"),
        )
        return

    # Upsert a Call row so the side-channel summarizer has a target to write
    # to. Idempotent against retry / reconnect on the same stream_sid.
    try:
        with db_session() as s:
            existing = (
                s.query(Call).filter(Call.twilio_stream_sid == stream_sid).one_or_none()
            )
            if existing is None:
                s.add(Call(twilio_stream_sid=stream_sid, caller_phone=caller_phone))
    except Exception:
        logger.exception("Failed to create Call row; continuing without it")

    try:
        async with OpenAIRealtimeSession(
            caller_phone=caller_phone, stream_sid=stream_sid
        ) as realtime:
            try:
                activity = _StreamActivity()
                now = asyncio.get_event_loop().time()
                activity.last_inbound = now
                activity.last_outbound = now
                tasks = [
                    asyncio.create_task(
                        _pump_twilio_to_realtime(websocket, realtime, activity),
                        name="twilio_to_realtime",
                    ),
                    asyncio.create_task(
                        _pump_realtime_to_twilio(
                            websocket, realtime, stream_sid, call_sid, activity
                        ),
                        name="realtime_to_twilio",
                    ),
                    asyncio.create_task(
                        _pump_keepalive(websocket, stream_sid, activity),
                        name="keepalive",
                    ),
                ]
                done, pending = await asyncio.wait(
                    tasks, return_when=asyncio.FIRST_COMPLETED
                )
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                for t in done:
                    exc = t.exception()
                    if exc is not None and not isinstance(exc, asyncio.CancelledError):
                        raise exc
            finally:
                realtime.mark_closed()
    except WebSocketDisconnect:
        logger.info("Twilio disconnected")
    except Exception:
        logger.exception("Stream bridge error")


async def _pump_twilio_to_realtime(
    websocket: WebSocket,
    realtime: OpenAIRealtimeSession,
    activity: _StreamActivity,
) -> None:
    """Forward Twilio media frames to OpenAI Realtime, base64-passthrough.

    Twilio's `event=media` payload is already base64-encoded g711_ulaw
    8kHz — exactly the format Realtime accepts on input_audio_buffer.
    No decode/re-encode, no resampling, no AudioBridge.
    """
    frames = 0
    try:
        while True:
            text = await websocket.receive_text()
            msg = json.loads(text)
            event = msg.get("event")
            if event == "media":
                activity.mark_inbound()
                if not realtime.end_requested():
                    await realtime.send_audio(msg["media"]["payload"])
                frames += 1
                if frames % 250 == 0:  # ~5s at 50fps
                    logger.info("twilio->realtime: %d frames sent", frames)
            elif event == "stop":
                logger.info("twilio sent stop after %d frames", frames)
                return
            elif event not in ("media", "connected", "start", "mark"):
                logger.info("twilio sent unknown event=%r", event)
    except WebSocketDisconnect:
        logger.info("twilio->realtime: WS disconnected after %d frames", frames)
        return
    except RuntimeError as e:
        # When the other pump closes the WS first (e.g. after end_call),
        # starlette raises RuntimeError("WebSocket is not connected")
        # rather than WebSocketDisconnect. Expected unwind; bubble
        # anything else.
        if "not connected" in str(e).lower():
            logger.info("twilio->realtime: WS already closed after %d frames", frames)
            return
        logger.exception("twilio->realtime: pump crashed after %d frames", frames)
        raise
    except Exception:
        logger.exception("twilio->realtime: pump crashed after %d frames", frames)
        raise


async def _pump_realtime_to_twilio(
    websocket: WebSocket,
    realtime: OpenAIRealtimeSession,
    stream_sid: str,
    call_sid: str,
    activity: _StreamActivity,
) -> None:
    """Forward Realtime audio deltas to Twilio, base64-passthrough.

    Realtime emits `response.audio.delta` with a base64-encoded
    g711_ulaw chunk; Twilio expects exactly that format on its
    `event=media` payload. Just shuffle the string between WebSockets.
    """
    chunks = 0
    try:
        async for evt in realtime.events():
            if evt.audio_b64:
                activity.mark_outbound()
                await websocket.send_text(
                    json.dumps(
                        {
                            "event": "media",
                            "streamSid": stream_sid,
                            "media": {"payload": evt.audio_b64},
                        }
                    )
                )
                realtime.note_outbound_audio()
                chunks += 1
                if chunks % 20 == 0:
                    logger.info("realtime->twilio: %d chunks sent", chunks)
            if evt.turn_complete:
                logger.info("realtime turn complete (chunks=%d)", chunks)
                if realtime.end_requested():
                    # Seal Realtime input immediately so post-hangup echo
                    # is not transcribed as caller speech.
                    await realtime.seal_for_hangup()
                    # The model asked to hang up. Sequence:
                    #   1) sleep ~1s so Twilio plays buffered goodbye audio
                    #   2) Twilio REST hangup so the caller's phone drops
                    #   3) close our WS as a backstop
                    logger.info("end_call honored; hanging up call %s", call_sid)
                    await asyncio.sleep(1.0)
                    await _hangup_twilio_call(call_sid)
                    try:
                        await websocket.close()
                    except Exception:
                        logger.exception("Error closing Twilio WS on end_call")
                    return
    except WebSocketDisconnect:
        logger.warning("realtime->twilio: WS disconnected after %d chunks", chunks)
        raise
    except Exception:
        logger.exception("realtime->twilio: pump crashed after %d chunks", chunks)
        raise


async def _pump_keepalive(
    websocket: WebSocket,
    stream_sid: str,
    activity: _StreamActivity,
) -> None:
    """Send µ-law silence on the Twilio stream during long quiet stretches.

    Some carriers/mobiles drop a call if the media stream goes fully silent
    for too long. After both directions have been quiet for SILENCE_THRESHOLD
    seconds, this trickles one 20ms silent frame per second until activity
    resumes. The caller hears nothing — it's purely a heartbeat for the
    network layer.

    Stops cleanly on WS errors (caller hung up / stream closed); also gets
    cancelled by the orchestrator when another pump exits first.
    """
    payload_b64 = base64.b64encode(_KEEPALIVE_SILENT_FRAME).decode("ascii")
    SILENCE_THRESHOLD = 8.0
    INTERVAL = 1.0
    sent = 0
    try:
        while True:
            await asyncio.sleep(INTERVAL)
            now = asyncio.get_event_loop().time()
            if (
                now - activity.last_inbound < SILENCE_THRESHOLD
                or now - activity.last_outbound < SILENCE_THRESHOLD
            ):
                continue
            try:
                await websocket.send_text(
                    json.dumps(
                        {
                            "event": "media",
                            "streamSid": stream_sid,
                            "media": {"payload": payload_b64},
                        }
                    )
                )
            except Exception:
                logger.info("keepalive: WS write failed; stopping")
                return
            sent += 1
            if sent == 1 or sent % 10 == 0:
                logger.info("keepalive: %d silent frame(s) sent during quiet", sent)
    except asyncio.CancelledError:
        return
