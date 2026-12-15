"""OpenAI Realtime API session wrapper — duplex audio over WebSocket.

Replaces `GeminiVoiceSession`. Same public surface (`send_audio`,
`events()`, `end_requested()`, `mark_closed()`) so `app/main.py` only
swaps the class and almost nothing else.

The big architectural win over Gemini Live: OpenAI Realtime accepts
**g711_ulaw 8 kHz natively** in both directions. Twilio streams exactly
that format. So there's NO audio conversion anywhere — the same base64
mulaw string Twilio sends gets forwarded straight to OpenAI, and
OpenAI's response.audio.delta strings get forwarded straight back. No
AudioBridge, no resampling, no µ-law encode/decode.

Turn handling: semantic_vad with eagerness=medium — waits for natural
utterance end without cutting mid-thought (high eagerness was interrupting
callers). interrupt_response=true lets the caller barge in between agent
turns.

PSTN echo: Twilio has no acoustic echo cancellation. While the agent
speaks, line bleed is transcribed as fake caller speech ("Thank you",
"Bye"). We gate inbound audio during agent playback + a short tail, and
clear the input buffer when the agent starts/stops speaking.

Function calling: Realtime emits `response.function_call_arguments.done`
when a call is fully argumented. We dispatch through `TOOL_REGISTRY`
(server-injecting `caller_phone` / `stream_sid` per the registry's
injection sets), reply with a `function_call_output` conversation item,
then `response.create` to let the model speak its follow-up.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator

from openai import AsyncOpenAI

from ai_agent.moderation import screen_caller_message
from ai_agent.prompt import build_system_instruction
from ai_agent.summarizer import CallSummarizer
from ai_agent.tool_registry import (
    TOOL_REGISTRY,
    TOOL_SCHEMAS,
    TOOLS_NEEDING_CALLER,
    TOOLS_NEEDING_STREAM_SID,
)
from app.db import session as db_session
from app.models import Call


logger = logging.getLogger(__name__)


MODEL_ID = "gpt-realtime"
# Realtime voices in GA: alloy, ash, ballad, coral, echo, sage, shimmer,
# verse, marin, cedar. OpenAI recommends marin/cedar for best quality.
# Marin is the default — swap at construction if you want a different
# timbre.
DEFAULT_VOICE = "marin"
# Soft cap on rambling; brevity is enforced primarily in the system prompt.
MAX_OUTPUT_TOKENS = 1024

# Turn detection — semantic_vad; medium waits for natural utterance end
# without cutting callers mid-thought. high eagerness was causing the agent
# to jump in too early. Does not slow replies once the caller has finished.
TURN_DETECTION = {
    "type": "semantic_vad",
    "eagerness": "medium",
    "interrupt_response": True,
    "create_response": True,
}

# PSTN echo tail after the last outbound chunk (note_outbound_audio). Keep short
# so the caller is not blocked from speaking; kick-off guard handles connect noise.
ECHO_GATE_TAIL_S = 0.45

# Drop inbound audio until the kick-off greeting produces audio.
KICKOFF_GUARD_S = 1.2

# After the agent finishes a turn, keep dropping inbound audio briefly so PSTN
# line echo is not transcribed as phantom "bye" / "thank you".
POST_AGENT_INPUT_MUTE_S = 0.85

_PHANTOM_FAREWELL_RE = re.compile(
    r"^(?:bye(?:-bye)?|goodbye|thank you|thanks|okay|ok|see you|talk to you later)[.!?\s]*$",
    re.IGNORECASE,
)

# Side-channel summarizer: first run after 5 caller messages, then every 5 more.
MIN_USER_MESSAGES_FOR_SUMMARY = 5
USER_MESSAGES_PER_SUMMARY_BATCH = 5

# Fixed refusal line spoken when the parallel moderation check flags a caller
# message. The agent confirms it's hanging up because it can't help — no LLM
# decision in the loop.
REFUSAL_LINE = (
    "I'm sorry, I can't help with that, so I'm going to end the call now. "
    "Take care."
)


@dataclass
class RealtimeEvent:
    """What the bridge consumes from `events()`.

    Mirrors GeminiEvent's shape so app/main.py's gemini→twilio pump can
    consume either source unchanged.
    """

    audio_b64: str | None = None  # base64-encoded mulaw 8kHz, Twilio-ready
    turn_complete: bool = False


class OpenAIRealtimeSession:
    """Resilient wrapper around the OpenAI Realtime WebSocket."""

    def __init__(
        self,
        caller_phone: str | None = None,
        stream_sid: str | None = None,
        voice: str = DEFAULT_VOICE,
    ) -> None:
        api_key = os.environ.get("OPENAI_API_KEY")
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY is not set in environment")
        self._client = AsyncOpenAI(api_key=api_key)
        self.caller_phone = caller_phone or "unknown"
        self.stream_sid = stream_sid or "unknown"
        self._voice = voice
        self._sid_tag = self.stream_sid[-6:] if self.stream_sid else "unknown"
        self._conn = None  # set in __aenter__
        self._ctx = None
        self._closed = False
        self._end_requested = False
        # PSTN echo gate — drop Twilio→Realtime frames while agent plays out.
        self._agent_playing_out = False
        self._echo_gate_until = 0.0
        self._dropped_echo_frames = 0
        self._awaiting_kickoff_audio = True
        self._kickoff_guard_until = 0.0
        self._had_outbound_this_turn = False
        self._call_started_at = 0.0
        self._last_agent_turn_end_at = 0.0
        self._post_agent_input_mute_until = 0.0
        # True after a legitimate input_audio_buffer.speech_started (not echo).
        self._caller_speech_valid = False
        # True while OpenAI is generating a response (audio or tool call).
        self._response_active = False
        # Inbound event queue for the events() generator.
        # loop runs in its own task and pushes processed events here.
        self._event_q: asyncio.Queue[RealtimeEvent] = asyncio.Queue()
        self._receive_task: asyncio.Task | None = None
        # Function-call accumulators keyed by call_id. Realtime streams
        # arguments incrementally; we collect them and dispatch when the
        # *.done event arrives. Some integrations only get the final
        # `arguments` string on .done, but we collect anyway as a guard.
        self._pending_calls: dict[str, dict[str, Any]] = {}
        # Live transcript + side-channel summarizer (fire-and-forget).
        self._transcript: list[dict[str, str]] = []
        self._last_summary_user_count = 0
        self._summarizer: CallSummarizer | None = None

    # --- public API ----------------------------------------------------------

    async def __aenter__(self) -> "OpenAIRealtimeSession":
        prior_summary = self._load_prior_summary()
        instructions = build_system_instruction(prior_summary)

        # GA endpoint: client.realtime (not client.beta.realtime). The
        # beta API shape was disabled server-side as of the GA cutover —
        # the old `conn.session.update(session={...})` form returns
        # `4000 invalid_request_error.beta_api_shape_disabled`. We use
        # raw `conn.send({...})` with the new flat JSON shape instead.
        self._ctx = self._client.realtime.connect(model=MODEL_ID)
        self._conn = await self._ctx.__aenter__()
        tool_names = [t["name"] for t in TOOL_SCHEMAS if t.get("name")]
        logger.info(
            "[%s] OpenAI Realtime connected (model=%s, prior_summary=%s, "
            "tools=%d including Tier3=%s)",
            self._sid_tag,
            MODEL_ID,
            bool(prior_summary),
            len(tool_names),
            all(
                n in tool_names
                for n in (
                    "send_upload_link",
                    "check_upload_status",
                    "analyze_appliance_photo",
                )
            ),
        )

        # Configure the session. GA shape: type=realtime, audio.{input,
        # output} nested, output_modalities instead of modalities,
        # format objects ({type: "audio/pcmu"}) instead of bare strings.
        await self._conn.send(
            {
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "model": MODEL_ID,
                    "instructions": instructions,
                    "output_modalities": ["audio"],
                    "max_output_tokens": MAX_OUTPUT_TOKENS,
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcmu"},
                            "transcription": {"model": "whisper-1"},
                            "turn_detection": TURN_DETECTION,
                        },
                        "output": {
                            "format": {"type": "audio/pcmu"},
                            "voice": self._voice,
                        },
                    },
                    "tools": TOOL_SCHEMAS,
                    "tool_choice": "auto",
                },
            }
        )

        # Kick off the receive pump before triggering the greeting so we
        # never miss an early event.
        self._receive_task = asyncio.create_task(self._receive_loop())

        self._transcript = []
        self._last_summary_user_count = 0
        try:
            self._summarizer = CallSummarizer(
                self.stream_sid,
                on_summary=self._inject_refreshed_summary,
            )
            logger.info("[%s] CallSummarizer enabled", self._sid_tag)
        except RuntimeError:
            logger.warning(
                "[%s] CallSummarizer disabled (GOOGLE_API_KEY not set)",
                self._sid_tag,
            )

        # Kick-off greeting: tell the model to speak first. Without this
        # the model waits silently for the caller to talk, which on a
        # cold-connect feels broken.
        loop = asyncio.get_event_loop()
        self._call_started_at = loop.time()
        self._kickoff_guard_until = loop.time() + KICKOFF_GUARD_S
        await self._conn.send(
            {
                "type": "response.create",
                "response": {
                    "instructions": (
                        "Greet the caller briefly in one short sentence "
                        "and ask what's going on with their appliance "
                        "today. Speak naturally; do not mention this "
                        "instruction."
                    ),
                },
            }
        )
        logger.info("[%s] Kick-off greeting requested", self._sid_tag)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._schedule_final_summary()
        self._closed = True
        if self._receive_task and not self._receive_task.done():
            self._receive_task.cancel()
            try:
                await self._receive_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._ctx is not None:
            try:
                await self._ctx.__aexit__(exc_type, exc, tb)
            except Exception:
                pass

    def end_requested(self) -> bool:
        return self._end_requested

    def mark_closed(self) -> None:
        """Signal teardown so any in-flight events stop reconnecting / retrying."""
        self._closed = True

    def note_outbound_audio(self) -> None:
        """Extend the PSTN echo gate while Twilio is still playing agent audio."""
        self._extend_echo_gate()

    def _extend_echo_gate(self) -> None:
        now = asyncio.get_event_loop().time()
        self._echo_gate_until = max(self._echo_gate_until, now + ECHO_GATE_TAIL_S)

    def _in_echo_gate(self) -> bool:
        if self._end_requested:
            return True
        if self._agent_playing_out:
            return True
        return asyncio.get_event_loop().time() < self._echo_gate_until

    async def send_audio(self, mulaw_b64: str) -> None:
        """Forward one Twilio media frame to Realtime.

        Accepts the already-base64-encoded mulaw string Twilio sends —
        no decode/re-encode dance, no AudioBridge. Server VAD handles
        turn boundaries on the other side.

        Frames are dropped during agent playback and a short post-playback
        tail so PSTN line echo is not transcribed as caller speech.
        """
        if self._closed or self._conn is None or self._end_requested:
            return
        now = asyncio.get_event_loop().time()
        if self._awaiting_kickoff_audio:
            self._dropped_echo_frames += 1
            return
        if now < self._post_agent_input_mute_until:
            self._dropped_echo_frames += 1
            return
        if self._in_echo_gate():
            self._dropped_echo_frames += 1
            if self._dropped_echo_frames % 250 == 0:
                logger.debug(
                    "[%s] echo gate: dropped %d inbound frames",
                    self._sid_tag,
                    self._dropped_echo_frames,
                )
            return
        try:
            await self._conn.send(
                {"type": "input_audio_buffer.append", "audio": mulaw_b64}
            )
        except Exception:
            logger.exception("[%s] input_audio_buffer.append failed", self._sid_tag)

    async def events(self) -> AsyncIterator[RealtimeEvent]:
        """Stream RealtimeEvents (audio chunks + turn_complete markers)."""
        while not self._closed:
            evt = await self._event_q.get()
            yield evt

    # --- internals -----------------------------------------------------------

    async def _receive_loop(self) -> None:
        """Pull events from the Realtime connection, fan into _event_q + dispatch."""
        try:
            async for event in self._conn:
                if self._closed:
                    return
                await self._handle_event(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[%s] Realtime receive loop crashed", self._sid_tag)
        finally:
            # Surface a final turn_complete so the consumer's `async for`
            # has a chance to wind down cleanly.
            try:
                self._event_q.put_nowait(RealtimeEvent(turn_complete=True))
            except asyncio.QueueFull:
                pass

    async def _handle_event(self, event) -> None:
        et = event.type
        # GA event names use the `response.output_audio.*` prefix (the
        # beta API used `response.audio.*` — the rename came with the GA
        # cutover and silently dropped all audio for us until we matched
        # the new strings). Same story for the transcript event.
        if et == "response.output_audio.delta":
            self._response_active = True
            # delta is a base64-encoded mulaw payload; Twilio takes the
            # same encoding so we pass it through verbatim.
            if self._awaiting_kickoff_audio:
                self._awaiting_kickoff_audio = False
                logger.info("[%s] Kick-off greeting audio started", self._sid_tag)
            self._had_outbound_this_turn = True
            if not self._agent_playing_out:
                self._agent_playing_out = True
                await self._clear_input_buffer("agent_output_started")
            self._event_q.put_nowait(RealtimeEvent(audio_b64=event.delta))
            return
        if et == "response.output_audio_transcript.done":
            # The agent's full spoken text for the turn — useful for logs.
            logger.info("[%s] agent said: %r", self._sid_tag, event.transcript)
            self._append_transcript("assistant", event.transcript)
            return
        if et == "conversation.item.input_audio_transcription.completed":
            if self._end_requested:
                logger.debug(
                    "[%s] ignored post-hangup caller transcript: %r",
                    self._sid_tag,
                    event.transcript,
                )
            elif self._should_ignore_caller_transcript(event.transcript):
                logger.info(
                    "[%s] ignored phantom caller transcript: %r",
                    self._sid_tag,
                    event.transcript,
                )
                await self._clear_input_buffer("phantom_caller_transcript")
            else:
                logger.info("[%s] caller said: %r", self._sid_tag, event.transcript)
                self._append_transcript("user", event.transcript)
                asyncio.create_task(self._screen_caller_turn(event.transcript))
                self._caller_speech_valid = False
            return
        if et == "response.function_call_arguments.delta":
            self._response_active = True
            call_id = event.call_id
            entry = self._pending_calls.setdefault(
                call_id, {"name": None, "arguments": ""}
            )
            if getattr(event, "name", None):
                entry["name"] = event.name
            entry["arguments"] += getattr(event, "delta", "") or ""
            return
        if et == "response.function_call_arguments.done":
            await self._dispatch_function_call(event)
            return
        if et in ("response.done", "response.cancelled"):
            self._response_active = False
            self._pending_calls.clear()
            if self._awaiting_kickoff_audio:
                logger.warning(
                    "[%s] Kick-off greeting %s before audio — retrying",
                    self._sid_tag,
                    "cancelled" if et == "response.cancelled" else "ended",
                )
                await self._retry_kickoff_greeting()
                if self._awaiting_kickoff_audio:
                    # Retry in flight — don't signal turn_complete with 0 chunks.
                    return
            self._awaiting_kickoff_audio = False
            self._maybe_schedule_summary()
            dropped = self._dropped_echo_frames
            if self._agent_playing_out or dropped:
                logger.info(
                    "[%s] agent turn ended (%s); echo gate tail %.2fs "
                    "(dropped %d inbound frames)",
                    self._sid_tag,
                    et,
                    ECHO_GATE_TAIL_S,
                    dropped,
                )
            self._agent_playing_out = False
            # Each outbound chunk already extended the tail via note_outbound_audio().
            # Extending again on response.done stacked ~450–650ms extra dead air.
            if not self._had_outbound_this_turn:
                self._extend_echo_gate()
            loop = asyncio.get_event_loop()
            self._last_agent_turn_end_at = loop.time()
            self._post_agent_input_mute_until = (
                self._last_agent_turn_end_at + POST_AGENT_INPUT_MUTE_S
            )
            self._dropped_echo_frames = 0
            self._had_outbound_this_turn = False
            # NOTE: do NOT reset _caller_speech_valid here. Whisper transcripts
            # arrive asynchronously, often AFTER response.done. Resetting here
            # dropped real late-arriving caller utterances as phantom. The flag
            # is reset only after a real transcript is consumed (see below).
            if dropped:
                await self._clear_input_buffer(et)
            self._event_q.put_nowait(RealtimeEvent(turn_complete=True))
            return
        if et == "error":
            err = getattr(event, "error", None)
            code = getattr(err, "code", None) if err is not None else None
            if code == "response_cancel_not_active":
                logger.debug("[%s] Realtime error (benign): %s", self._sid_tag, event)
            else:
                logger.warning("[%s] Realtime error: %s", self._sid_tag, event)
            return
        if et == "input_audio_buffer.speech_started":
            if self._awaiting_kickoff_audio:
                logger.debug(
                    "[%s] VAD: speech_started during kick-off guard — discarding",
                    self._sid_tag,
                )
                await self._clear_input_buffer("kickoff_speech_started")
                return
            if self._in_echo_gate():
                logger.info(
                    "[%s] VAD: speech_started during echo gate — discarding",
                    self._sid_tag,
                )
                await self._clear_input_buffer("echo_gate_speech_started")
                return
            logger.info("[%s] VAD: speech_started", self._sid_tag)
            self._caller_speech_valid = True
            return
        if et == "input_audio_buffer.speech_stopped":
            if self._awaiting_kickoff_audio:
                logger.debug(
                    "[%s] VAD: speech_stopped during kick-off guard — discarding",
                    self._sid_tag,
                )
                await self._clear_input_buffer("kickoff_speech_stopped")
                return
            if self._in_echo_gate():
                logger.info(
                    "[%s] VAD: speech_stopped during echo gate — discarding",
                    self._sid_tag,
                )
                await self._clear_input_buffer("echo_gate_speech_stopped")
                await self._cancel_in_progress_response("echo_gate_speech_stopped")
                return
            logger.info("[%s] VAD: speech_stopped", self._sid_tag)
            return
        # Everything else (session.created/updated, rate_limits, etc.)
        # we just ignore — they're informational only.

    async def _clear_input_buffer(self, reason: str) -> None:
        """Discard buffered inbound audio (PSTN echo / stale VAD segments)."""
        if self._closed or self._conn is None:
            return
        try:
            await self._conn.send({"type": "input_audio_buffer.clear"})
            logger.debug("[%s] input_audio_buffer.clear (%s)", self._sid_tag, reason)
        except Exception:
            logger.exception("[%s] input_audio_buffer.clear failed", self._sid_tag)

    async def _cancel_in_progress_response(self, reason: str) -> None:
        """Best-effort cancel when echo VAD triggered a phantom turn."""
        if self._closed or self._conn is None:
            return
        if not self._response_active and not self._agent_playing_out:
            return
        try:
            await self._conn.send({"type": "response.cancel"})
            logger.debug("[%s] response.cancel (%s)", self._sid_tag, reason)
        except Exception:
            logger.debug("[%s] response.cancel skipped (%s)", self._sid_tag, reason)

    async def _retry_kickoff_greeting(self) -> None:
        """Re-request greeting if PSTN noise cancelled the first response."""
        if self._closed or self._conn is None or self._end_requested:
            return
        loop = asyncio.get_event_loop()
        self._kickoff_guard_until = loop.time() + KICKOFF_GUARD_S
        try:
            await self._conn.send(
                {
                    "type": "response.create",
                    "response": {
                        "instructions": (
                            "Greet the caller briefly in one short sentence "
                            "and ask what's going on with their appliance "
                            "today. Speak naturally; do not mention this "
                            "instruction."
                        ),
                    },
                }
            )
            logger.info("[%s] Kick-off greeting re-requested", self._sid_tag)
        except Exception:
            logger.exception("[%s] Kick-off greeting retry failed", self._sid_tag)
            self._awaiting_kickoff_audio = False

    def _should_ignore_caller_transcript(self, text: str | None) -> bool:
        """Drop PSTN phantom transcripts — line echo, not real caller speech."""
        cleaned = (text or "").strip()
        if not cleaned:
            return True
        if self._awaiting_kickoff_audio:
            return True
        # Whisper can transcribe agent bleed without a real speech_started event.
        if not self._caller_speech_valid:
            return True
        if not _PHANTOM_FAREWELL_RE.match(cleaned):
            return False
        now = asyncio.get_event_loop().time()
        if self._in_echo_gate():
            return True
        if now - self._last_agent_turn_end_at < 5.0:
            return True
        # First transcribed "user" line is often phantom echo after agent speaks.
        if self._user_message_count() == 0:
            return True
        return False

    async def _screen_caller_turn(self, text: str) -> None:
        """Parallel moderation check on the latest caller transcript.

        Fires concurrently with the model's normal response generation. If
        the caller's message trips a hangup category, we cancel the
        in-flight response and force the agent to speak the fixed refusal
        line — the existing turn_complete → end_requested → hangup path
        then closes the call.
        """
        if self._closed or self._end_requested:
            return
        try:
            flagged, category = await screen_caller_message(text)
        except Exception:
            logger.exception("[%s] Moderation screen crashed", self._sid_tag)
            return
        if not flagged or self._closed or self._end_requested:
            return
        logger.warning(
            "[%s] Moderation flagged caller turn (category=%s); forcing refusal hangup",
            self._sid_tag,
            category,
        )
        await self._force_refusal_hangup()

    async def _force_refusal_hangup(self) -> None:
        """Cancel any in-flight response, speak the fixed refusal line, hang up."""
        if self._closed or self._conn is None or self._end_requested:
            return
        self._end_requested = True
        await self.seal_for_hangup()
        await self._cancel_in_progress_response("moderation_refusal")
        try:
            # Force the model to speak the literal refusal line — no
            # paraphrasing, no extra sentences. The realtime model is the
            # only TTS path we have; instructions pin the exact output.
            await self._conn.send(
                {
                    "type": "response.create",
                    "response": {
                        "instructions": (
                            "Say exactly this and nothing else, in a calm "
                            "voice, then stop: "
                            f"\"{REFUSAL_LINE}\""
                        ),
                    },
                }
            )
        except Exception:
            logger.exception(
                "[%s] Failed to dispatch refusal response.create", self._sid_tag
            )

    async def seal_for_hangup(self) -> None:
        """Stop accepting caller audio once a hangup is in flight."""
        self._echo_gate_until = float("inf")
        await self._clear_input_buffer("seal_for_hangup")

    def _append_transcript(self, role: str, text: str | None) -> None:
        """Accumulate Whisper transcripts for the side-channel summarizer."""
        cleaned = (text or "").strip()
        if not cleaned:
            return
        if self._transcript and self._transcript[-1]["role"] == role:
            self._transcript[-1]["text"] = (
                f"{self._transcript[-1]['text']} {cleaned}".strip()
            )
        else:
            self._transcript.append({"role": role, "text": cleaned})

    def _user_message_count(self) -> int:
        return sum(1 for t in self._transcript if t.get("role") == "user")

    def _maybe_schedule_summary(self) -> None:
        """Fire-and-forget summarization — never blocks the voice hot path."""
        if self._summarizer is None or not self._transcript:
            return
        user_count = self._user_message_count()
        if user_count < MIN_USER_MESSAGES_FOR_SUMMARY:
            return
        delta = user_count - self._last_summary_user_count
        if delta < USER_MESSAGES_PER_SUMMARY_BATCH:
            return
        self._last_summary_user_count = user_count
        self._summarizer.schedule([dict(t) for t in self._transcript])
        logger.debug(
            "[%s] Summarizer scheduled (user_messages=%d, turns=%d)",
            self._sid_tag,
            user_count,
            len(self._transcript),
        )

    async def _inject_refreshed_summary(self, summary: str) -> None:
        """Push the latest DB summary into the live session instructions."""
        if self._closed or self._conn is None or self._end_requested:
            return
        instructions = build_system_instruction(summary)
        try:
            await self._conn.send(
                {
                    "type": "session.update",
                    "session": {
                        "type": "realtime",
                        "instructions": instructions,
                    },
                }
            )
            logger.info(
                "[%s] Injected refreshed summary (%d chars)",
                self._sid_tag,
                len(summary),
            )
        except Exception:
            logger.exception("[%s] Failed to inject refreshed summary", self._sid_tag)

    def _schedule_final_summary(self) -> None:
        """Queue a last summary flush — fire-and-forget, never blocks hangup."""
        if self._summarizer is None:
            return
        user_count = self._user_message_count()
        if user_count < MIN_USER_MESSAGES_FOR_SUMMARY:
            return
        if user_count > self._last_summary_user_count:
            self._last_summary_user_count = user_count
            self._summarizer.schedule([dict(t) for t in self._transcript])
            logger.debug(
                "[%s] Final summary scheduled async (not blocking teardown)",
                self._sid_tag,
            )

    def _resolve_function_call_args(self, event) -> tuple[str | None, str, str]:
        """Merge streamed argument deltas with the *.done payload."""
        call_id = event.call_id
        pending = self._pending_calls.pop(call_id, None)
        name = getattr(event, "name", None) or (pending["name"] if pending else None)
        done_args = getattr(event, "arguments", None) or ""
        streamed = (pending or {}).get("arguments", "")
        # GA Realtime sometimes emits a truncated `arguments` on .done; deltas
        # hold the full JSON string.
        if streamed and len(streamed) >= len(done_args):
            args_str = streamed
        else:
            args_str = done_args or streamed or "{}"
        return name, call_id, args_str

    async def _dispatch_function_call(self, event) -> None:
        """Run a tool and submit the result back to Realtime."""
        name, call_id, args_str = self._resolve_function_call_args(event)
        if not name:
            logger.warning(
                "[%s] Tool call missing name (call_id=%s)", self._sid_tag, call_id
            )
            await self._submit_tool_result(call_id, {"error": "missing tool name"})
            return
        try:
            model_args = json.loads(args_str)
        except json.JSONDecodeError:
            logger.error(
                "[%s] Tool %s: bad args JSON: %r",
                self._sid_tag,
                name,
                args_str[:200],
            )
            await self._submit_tool_result(call_id, {"error": "bad arguments"})
            return

        fn = TOOL_REGISTRY.get(name)
        if fn is None:
            logger.warning("[%s] Tool %s — UNKNOWN", self._sid_tag, name)
            await self._submit_tool_result(call_id, {"error": f"unknown tool {name}"})
            return

        args = dict(model_args)
        if name in TOOLS_NEEDING_CALLER:
            args["caller_phone"] = self.caller_phone
        if name in TOOLS_NEEDING_STREAM_SID:
            args["stream_sid"] = self.stream_sid
        logger.info("[%s] Tool call: %s args=%s", self._sid_tag, name, model_args)

        started = asyncio.get_event_loop().time()
        try:
            raw = await asyncio.to_thread(fn, **args)
            result: dict[str, Any] = {"result": raw}
            ok = True
        except Exception as e:  # noqa: BLE001
            logger.exception("[%s] Tool %s failed", self._sid_tag, name)
            result = {"error": str(e)}
            ok = False
        duration_ms = int((asyncio.get_event_loop().time() - started) * 1000)
        logger.info(
            "[%s] Tool result: %s ok=%s duration_ms=%d -> %s",
            self._sid_tag,
            name,
            ok,
            duration_ms,
            result,
        )

        await self._submit_tool_result(call_id, result)

    async def _submit_tool_result(
        self,
        call_id: str,
        result: dict[str, Any],
    ) -> None:
        """Send the tool's result back as a conversation item, then ask the model to continue."""
        if self._closed or self._conn is None:
            return
        try:
            await self._conn.send(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps(result),
                    },
                }
            )
            if not self._end_requested:
                await self._conn.send({"type": "response.create"})
        except Exception:
            logger.exception("[%s] Failed to submit tool result", self._sid_tag)

    def _load_prior_summary(self) -> str | None:
        if not self.stream_sid or self.stream_sid == "unknown":
            return None
        try:
            with db_session() as s:
                call = (
                    s.query(Call)
                    .filter(Call.twilio_stream_sid == self.stream_sid)
                    .one_or_none()
                )
                return call.summary if call else None
        except Exception:
            logger.exception("Failed to load prior summary; continuing without it")
            return None
