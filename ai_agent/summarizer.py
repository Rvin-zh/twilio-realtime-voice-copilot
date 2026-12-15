"""Side-channel call summarizer.

Runs gemini-3.5-flash on a transcript snapshot (batched, fire-and-forget)
and writes the result to Call.summary / Call.key_facts. Wired to
OpenAIRealtimeSession (and formerly Gemini Live) — never blocks the voice
agent; summarization stays off the conversational hot path.

Concurrency: at-most-one in-flight summarization per call. While one is
running, new turn_complete events overwrite a single 'pending' snapshot.
When the current run finishes, if a pending snapshot exists, one more run
fires with the freshest state. This coalesces bursts without queueing
unboundedly.

On reconnect (Gemini `go_away` / 15-min cap) the voice session MAY call
`drain()` with a short timeout so a freshly-opened session re-seeds from
the latest summary. Normal call hangup does NOT drain — summaries finish
in the background without blocking teardown.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
from typing import Any, Awaitable, Callable

from google import genai
from google.genai import types

from ai_agent.gemini_config import subagent_config
from app.db import session
from app.models import Call


OnSummary = Callable[[str], "Awaitable[None] | None"]


logger = logging.getLogger(__name__)


SUMMARIZER_MODEL = "gemini-3.5-flash"


# Strong references to in-flight summary tasks. asyncio only holds WEAK
# references to tasks, so a fire-and-forget summary scheduled at call
# teardown (when the session object is about to be GC'd) can vanish
# mid-flight. Tracking here keeps it alive until it completes.
_BACKGROUND_TASKS: set[asyncio.Task] = set()


def _spawn_tracked(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


_SYSTEM_INSTRUCTION = """\
You watch a live phone call between a VoiceOps service voice agent and
a caller. Produce a SHORT cumulative summary of the call so far and a
structured key_facts object.

Always restate everything important from earlier in the call — the voice
agent will only see your latest output, so nothing carries over implicitly.
Focus on: the appliance, the symptom, zip code, any slot under discussion,
caller name, and which step the agent is on (troubleshooting / scheduling /
booking / cancelling / rescheduling).

CRITICAL — zip code: if the caller has mentioned a 5-digit zip code at ANY
point in the call (even in passing, in a side-comment, or before the agent
formally asked), you MUST capture it in both the summary text and
key_facts.zip_code. Losing the zip means the agent will re-ask the caller,
which is the kind of mistake we are explicitly trying to prevent. Once
captured, it stays in every subsequent summary until the call ends.

Output ONLY valid JSON matching the schema. No markdown, no commentary.
"""


_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "summary": types.Schema(
            type=types.Type.STRING,
            description=("2-6 sentence cumulative narrative of the call so far."),
        ),
        "key_facts": types.Schema(
            type=types.Type.OBJECT,
            properties={
                "appliance": types.Schema(type=types.Type.STRING),
                "symptom": types.Schema(type=types.Type.STRING),
                "zip_code": types.Schema(type=types.Type.STRING),
                "customer_name": types.Schema(type=types.Type.STRING),
                "technician_id": types.Schema(type=types.Type.INTEGER),
                "slot_id": types.Schema(type=types.Type.INTEGER),
                "confirmation_code": types.Schema(type=types.Type.STRING),
            },
        ),
    },
    required=["summary"],
)


def _render_transcript(turns: list[dict[str, str]]) -> str:
    lines = []
    for t in turns:
        role = "Caller" if t.get("role") == "user" else "Agent"
        text = (t.get("text") or "").strip()
        if text:
            lines.append(f"{role}: {text}")
    return "\n".join(lines)


def _persist(stream_sid: str, summary: str, key_facts: dict | None) -> bool:
    if not stream_sid or stream_sid == "unknown":
        return False
    with session() as s:
        call = s.query(Call).filter(Call.twilio_stream_sid == stream_sid).one_or_none()
        if call is None:
            return False
        call.summary = summary
        if key_facts is not None:
            call.key_facts = key_facts
        return True


class CallSummarizer:
    """Per-call summarizer: at-most-one running + at-most-one pending."""

    def __init__(
        self,
        stream_sid: str,
        on_summary: OnSummary | None = None,
    ) -> None:
        """`on_summary` is invoked with the latest summary string after each
        successful persist. Sync or async callable. Used by the Live voice
        session to inject the refreshed summary back into the audio model so
        it doesn't drift over long calls.
        """
        api_key = os.environ.get("GOOGLE_API_KEY") or os.environ.get("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError("GOOGLE_API_KEY is not set in environment")
        self._client = genai.Client(api_key=api_key)
        self._stream_sid = stream_sid
        self._running: asyncio.Task | None = None
        self._pending: list[dict[str, str]] | None = None
        self._sid_tag = stream_sid[-6:] if stream_sid else "unknown"
        self._on_summary = on_summary

    def schedule(self, transcript: list[dict[str, str]]) -> None:
        """Fire-and-forget. If one is already running, coalesce onto pending."""
        if not transcript:
            return
        snapshot = [dict(t) for t in transcript]
        if self._running is not None and not self._running.done():
            self._pending = snapshot
            return
        self._running = _spawn_tracked(self._run(snapshot))

    async def _run(self, snapshot: list[dict[str, str]]) -> None:
        try:
            await self._summarize_and_persist(snapshot)
        except Exception:
            logger.exception("[%s] Summarizer failed", self._sid_tag)
        finally:
            pending, self._pending = self._pending, None
            if pending is not None:
                self._running = _spawn_tracked(self._run(pending))
            else:
                self._running = None

    async def _summarize_and_persist(self, snapshot: list[dict[str, str]]) -> None:
        rendered = _render_transcript(snapshot)
        if not rendered:
            return
        started = asyncio.get_event_loop().time()
        logger.info(
            "[%s] Summarizing transcript (turns=%d, chars=%d)",
            self._sid_tag,
            len(snapshot),
            len(rendered),
        )
        response = await self._client.aio.models.generate_content(
            model=SUMMARIZER_MODEL,
            contents=[
                types.Content(role="user", parts=[types.Part(text=rendered)]),
            ],
            config=subagent_config(
                system_instruction=_SYSTEM_INSTRUCTION,
                response_mime_type="application/json",
                response_schema=_RESPONSE_SCHEMA,
                temperature=0.0,
            ),
        )
        payload = self._parse_response(response)
        if payload is None:
            return
        summary = (payload.get("summary") or "").strip()
        if not summary:
            return
        key_facts = payload.get("key_facts") or None
        ok = await asyncio.to_thread(
            _persist,
            self._stream_sid,
            summary,
            key_facts,
        )
        duration_ms = int((asyncio.get_event_loop().time() - started) * 1000)
        logger.info(
            "[%s] Summary persisted=%s duration_ms=%d summary=%r key_facts=%s",
            self._sid_tag,
            ok,
            duration_ms,
            summary,
            key_facts,
        )
        # Notify the Live voice session so it can inject the refreshed
        # summary into the audio model. Best-effort: any failure inside
        # the callback (e.g. session mid-reconnect, WS closed) is logged
        # but not allowed to break the summarizer pipeline.
        if self._on_summary is not None:
            try:
                result = self._on_summary(summary)
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception(
                    "[%s] on_summary callback raised; continuing",
                    self._sid_tag,
                )

    @staticmethod
    def _parse_response(response: Any) -> dict | None:
        parsed = getattr(response, "parsed", None)
        if isinstance(parsed, dict):
            return parsed
        text = getattr(response, "text", None)
        if not text:
            return None
        try:
            obj = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            logger.warning("Summarizer returned non-JSON; skipping")
            return None
        return obj if isinstance(obj, dict) else None

    async def drain(self, timeout: float = 0.8) -> None:
        """Bounded wait for in-flight + pending work.

        On reconnect, gives the in-flight summary a moment to land so the new
        Live session reads the freshest Call.summary. If we can't finish in
        `timeout`, we proceed — at worst the new session is a turn behind,
        which is what we'd have without this drain at all.
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while True:
            task = self._running
            if task is None or task.done():
                return
            remaining = deadline - asyncio.get_event_loop().time()
            if remaining <= 0:
                logger.info("[%s] Summarizer drain timeout", self._sid_tag)
                return
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
            except asyncio.TimeoutError:
                logger.info("[%s] Summarizer drain timeout", self._sid_tag)
                return
            except Exception:
                # Already logged inside _run.
                pass
            # Loop in case _run kicked off a pending follow-up.
