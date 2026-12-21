# Real-Time Voice Agent & Call Copilot Architecture Guide

This guide covers the shared telephony and latency design behind both patterns in this repository: **autonomous inbound/outbound voice agents** and **live dual-track call copilots**.

## 1. Handling Real Phone Audio (8 kHz PSTN, Echo & Barge-In)

Real phone lines behave very differently from browser microphones. Three details in `ai_agent/openai_realtime.py` prevent the most common production failures:

- **Native 8 kHz `g711_ulaw` End-to-End:** Matching Twilio Media Streams directly avoids transcoding overhead and cuts turn latency in both directions.
- **Natural Turn-Taking (`semantic_vad`):** Using `type="semantic_vad"` with `eagerness="medium"` and `interrupt_response=True` lets callers pause naturally (for example while reading numbers or thinking) without being cut off, while still allowing clean caller barge-in when they speak over the agent.
- **PSTN Echo Gate:** Twilio PSTN audio does not include acoustic echo cancellation. While the agent speaks (plus a short tail window after playback), inbound frames are gated so carrier echo is not transcribed as phantom caller turns.
- **Dual-Track Separation (Copilot Mode):** Setting `track="both_tracks"` on Twilio `<Stream>` separates the caller (`inbound`) and live rep (`outbound`) streams at the telephony layer, avoiding speaker-diarization lag and cross-talk errors.
  - *Caller turns* trigger real-time answers, objection responses, or qualification/booking logic.
  - *Rep turns* can be checked deterministically against approved pricing, policy, or disclosure sheets to surface instant alerts on off-sheet terms.

## 2. Keeping Heavy Reasoning Off the Live Call Path

Sending every live utterance through a large reasoning model creates noticeable dead air (often 4s to 9s including tool calls and database round trips). Splitting work into three tiers keeps both autonomous agents and live copilots responsive:

1. **Deterministic Code First (~10 to 30ms):** Validate schemas, availability windows, approved pricing/contract sheets, permissions, and opt-out rules directly in Python/PostgreSQL with zero hallucinated numbers.
2. **Parallel Safety & Fast Sub-Agent (~80 to 600ms):**
   - `ai_agent/moderation.py` runs `omni-moderation-latest` (~80 to 200ms p50) in parallel with the live loop rather than blocking before every reply.
   - `ai_agent/proposer.py` routes structured mid-call suggestions, policy checks, and lookups to low-latency models (**Gemini Flash**, **Claude Haiku**, or **GPT-4o-mini**) fed by compact rolling state from `ai_agent/summarizer.py`.
3. **Async Post-Call / Heavy Analysis:** Run heavier frontier models (**Claude Sonnet** or equivalent) only after hang-up or off the hot path for deep CRM summaries, compliance checklists, coaching reviews, and follow-up drafts.

## 3. Clean Extension Paths (Handover, Voicemail & Replay Testing)

- **Warm Human Handover:** Combine parallel moderation triggers, low-confidence turn counters, or caller opt-out intent with Twilio call redirects / TwiML `<Dial>` while pushing the rolling PostgreSQL summary card so the human never asks callers to repeat themselves.
- **Outbound Voicemail Handling:** Attach Twilio Answering Machine Detection (AMD) ahead of the live session so voicemail beeps trigger a brief compliant message or callback reschedule rather than running a full conversation loop.
- **Media Streams vs. Separate STT/TTS:** Connecting Media Streams straight to a realtime voice model minimizes response delay and improves natural barge-in. When strict word-for-word script control by a specific text LLM (such as Claude) matters more than sub-second speech-to-speech latency, pairing Twilio with separate streaming STT/TTS lets the text model govern every turn directly.

## 4. Benchmarking Models Before Live Rollout

`scripts/compare_proposer_models.py` runs identical transcript fixtures across candidate models to compare **p50/p95 latency**, **structured JSON accuracy**, and **cost per call** before locking in a stack for a live pilot.
