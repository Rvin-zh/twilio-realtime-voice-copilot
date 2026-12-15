# Real-Time Call Copilot Architecture & Latency Guide

## 1. Why Dual-Track Twilio Audio Beats Diarization

Using Twilio Media Streams with `track="both_tracks"` separates the **Customer** (`inbound`) and **Sales Rep** (`outbound`) audio streams at the telephony layer. This avoids speaker-diarization mistakes during cross-talk and lets the system distinguish immediately between:
- **Customer utterances** -> trigger pricing answers and objection-handling cards.
- **Rep utterances** -> run real-time quote verification against approved pricing and contract sheets, raising a visual alert if a quoted rate, promo, bandwidth tier, or contract length does not match approved terms.

## 2. Why Not Send Every Live Turn to a Heavyweight Model?

Heavy frontier models (such as Claude Sonnet/Opus) are great for nuanced post-call analysis, but on a live phone call their time-to-first-token (1.5s–4s+) plus network round trips can make suggestions arrive after the conversation has already moved on.

A **two-tier latency budget** keeps live rep assistance responsive (<1s end-to-end):

1. **Deterministic Lookup First (~10–30ms):** Parse speeds, contract lengths (12/24/36 mo), and monthly rates from transcripts and check them directly against structured approved pricing sheets (JSON/PostgreSQL) — zero hallucinated prices.
2. **Fast Live Coaching Model (~250–600ms):** Use low-latency models (**Gemini 2.5 Flash**, **Claude Haiku**, or **GPT-4o-mini**) with compact rolling context (`ai_agent/summarizer.py`) for objection responses and plain-English phrasing.
3. **Deep Post-Call Model (Async after hang-up):** Use **Claude Sonnet** (or equivalent) once the call ends to produce the full structured CRM summary, compliance checklist, and follow-up tasks.

## 3. Benchmarking Models Before Pilot Rollout

`scripts/compare_proposer_models.py` demonstrates running identical transcript fixtures across candidate models to compare **p50/p95 latency**, **structured JSON accuracy**, and **cost per call** before locking in the stack for a 3-rep pilot.
