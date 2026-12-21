# Twilio Real-Time Voice Agent & Live Call Copilot (Sanitized Reference)

A sanitized, runnable reference implementation extracted from a private production Twilio voice system. It demonstrates **Twilio Media Streams** (`WebSocket`), native **8 kHz `g711_ulaw`** audio handling, **turn-taking and PSTN echo control**, **fast-path sub-agents** (keeping heavy LLM work off the live call path), **parallel moderation**, **rolling transcript summarization**, **model latency benchmarking**, **deterministic backend tools**, PostgreSQL persistence, and automated unit tests.

> **Note:** Client-specific branding, proprietary documents, uploaded media, and credentials have been stripped so the core Twilio + real-time AI architecture can be reviewed cleanly.

---

## Two Production Patterns Supported

This codebase serves as a single foundation for two real-world telephony workflows:

1. **Autonomous Inbound & Outbound Voice Agents** (lead qualification, document chasing, scheduling/booking, diagnostic intake, and human handover)
2. **Real-Time Live Call Copilots** (dual-track Customer/Agent transcription, instant pricing/policy checks, objection or compliance cards, mismatch alerts, and post-call CRM logging)

| Capability in This Repo | File(s) | Autonomous Voice Agent Use | Live Call Copilot Use |
|---|---|---|---|
| **Twilio Voice Webhook & Media Stream** | `app/main.py`, `scripts/update_twilio_webhook.py`, `scripts/debug_twilio.py` | Answer or place calls over `/twilio/voice` and stream live `8 kHz g711_ulaw` audio on `/twilio/stream` | Enable `track="both_tracks"` on Twilio `<Stream>` to separate **Caller** and **Rep** audio without diarization lag |
| **Realtime Audio, Barge-In & Echo Gate** | `ai_agent/openai_realtime.py`, `ai_agent/gemini_config.py` | `semantic_vad` (`eagerness="medium"`), `interrupt_response=True` barge-in, and a PSTN echo gate that drops phantom carrier-echo turns | Pipe dual-track streams into low-latency streaming STT for speaker-tagged partials with clean turn boundaries |
| **Fast-Path Sub-Agent & Latency Benchmarks** | `ai_agent/proposer.py`, `scripts/compare_proposer_models.py` | Move heavier lookups, scheduling choices, and structured extraction off the live audio loop to avoid dead air | Route live coaching cards and policy checks to fast models (**Gemini Flash / Claude Haiku / GPT-4o-mini**) + table lookups |
| **Rolling Transcript Summarizer** | `ai_agent/summarizer.py` | Maintain compact call state in PostgreSQL so transfers, retries, and follow-ups carry full context | Emit structured post-call summaries, quoted terms, action items, and disposition JSON to CRM APIs |
| **Parallel Safety & Moderation** | `ai_agent/moderation.py` | Run `omni-moderation-latest` (~80 to 200ms p50) in parallel with the live loop so safety checks do not add turn lag | Detect compliance issues, caller frustration, or escalation triggers without slowing down live coaching updates |
| **Deterministic Tool & Policy Guards** | `ai_agent/tool_registry.py`, `ai_agent/tools.py`, `ai_agent/slot_preferences.py` | Execute typed booking, availability, email, and deal-state lookups strictly in code | Compare quoted rates, durations, fees, and contract terms against approved reference sheets and alert on mismatches |
| **Uploads, Notifications & Diagnostics** | `app/upload_routes.py`, `app/vision.py`, `app/email_service.py` | Handle optional media/document follow-ups and confirmation/handover emails cleanly | Attach post-call checklists, transcripts, and structured audit notifications |
| **Persistence, Docker & Tests** | `app/db.py`, `app/models.py`, `Dockerfile`, `docker-compose.yml`, `scripts/run_unit_tests.py` | Store call records, summaries, state, and audit logs with reproducible Docker deploys and unit tests | Persist call logs, reference pricing/policy tables, alert history, and CRM sync status |

---

## Architecture Overview

```text
Twilio PSTN Call (Inbound / Outbound / Dual-Track)
        |
        v  WebSocket (/twilio/stream, 8 kHz g711_ulaw)
FastAPI Real-Time Gateway (app/main.py)
        |
        +---> LIVE AUDIO / HOT PATH (ai_agent/openai_realtime.py)
        |       - semantic_vad (eagerness="medium") + natural barge-in
        |       - PSTN echo gate (drops carrier echo / phantom turns)
        |       - Autonomous mode: direct conversational replies
        |       - Copilot mode: dual-track speaker-tagged partials
        |
        +---> PARALLEL BACKGROUND & FAST-PATH CHECKS (Zero Dead Air)
        |       - Moderation (ai_agent/moderation.py, ~80 to 200ms p50)
        |       - Fast sub-agent (ai_agent/proposer.py, low-latency model)
        |       - Deterministic tools & policy/sheet lookups (ai_agent/tools.py)
        |       - Slot/callback logic (ai_agent/slot_preferences.py)
        |
        +---> STATE, SUMMARY & HANDOVER (ai_agent/summarizer.py + app/db.py)
                - Rolling call state & audit logs in PostgreSQL
                - Structured post-call summary & CRM/deal webhook payload
                - Email confirmations & optional follow-up links
```

### Common Production Extensions
Because the telephony webhook, streaming loop, parallel moderation, and rolling PostgreSQL state are decoupled, teams commonly add these two pieces on top without rewriting the core server:
- **Outbound Voicemail & Warm Handover:** Pair Twilio Answering Machine Detection (AMD) and TwiML `<Dial>` redirects with the rolling summary from `ai_agent/summarizer.py` so human reps or brokers receive a compact handover card before answering.
- **Compliance & Replay Evaluation:** Add upfront AI-disclosure/consent prompts, PII masking, and offline transcript replay suites in CI (re-running prompt or tool changes against anonymized past calls) before promoting changes to live traffic.

See [ARCHITECTURE.md](./ARCHITECTURE.md) for latency budgets, PSTN echo/barge-in design, model-tier trade-offs, and evaluation guidance.

---

## Repository Layout

```text
app/
  main.py              FastAPI server, /twilio/voice TwiML webhook, /twilio/stream WebSocket
  db.py, models.py     PostgreSQL + SQLAlchemy 2.0 session & schema layer
  config.py            Environment-driven configuration
  seed.py              Sample synthetic database seeder
  email_service.py     Transactional confirmation & notification emails
  upload_routes.py     Supporting file upload endpoints
  vision.py            Deterministic photo/document inspection helpers
ai_agent/
  openai_realtime.py   Real-time WebSocket audio session, semantic_vad, echo gate & tool loop
  gemini_config.py     Fast-model (Gemini Flash) client configuration (low-latency mode)
  proposer.py          Off-hot-path sub-agent for structured real-time decisions/suggestions
  summarizer.py        Rolling live call summarizer & structured output extractor
  tool_registry.py     Typed tool definitions and schema contracts
  tools.py             Deterministic backend tool handlers
  slot_preferences.py  Scheduling & time-slot matching helpers
  moderation.py        Parallel safety & policy moderation (omni-moderation-latest)
  prompt.py            System prompt assembly & policy framing
scripts/
  compare_proposer_models.py   Side-by-side latency & quality benchmark across models
  debug_twilio.py              Twilio webhook & call-log diagnostics
  update_twilio_webhook.py     Programmatic Twilio webhook configuration
  run_unit_tests.py            Automated unit test runner
  test_*_unit.py               Focused unit tests (realtime, proposer, summarizer, moderation, tools, prompts)
  test_tier3_integration.py    End-to-end integration test script
```

---

## Live Recorded E2E Examples

A sanitized end-to-end test suite (synthetic caller audio via OpenAI TTS `gpt-4o-mini-tts` encoded to native 8 kHz `g711_ulaw`, streamed over the real local `/twilio/stream` WebSocket) is included in [`examples/live_demo_2026-12-21/`](./examples/live_demo_2026-12-21/):

- **Full Report:** [`DEMO_REPORT.md`](./examples/live_demo_2026-12-21/DEMO_REPORT.md)
- **Scenario 1 (Diagnostic Intake & Deterministic Slot Lookup, 45.65s):** [`full_call.wav`](./examples/live_demo_2026-12-21/recordings/scenario_1_booking_happy_path/full_call.wav) | [`transcript.txt`](./examples/live_demo_2026-12-21/recordings/scenario_1_booking_happy_path/transcript.txt) | Tool latency: **14.1 ms**
- **Scenario 2 (Caller Barge-In & Preference Correction, 49.45s):** [`full_call.wav`](./examples/live_demo_2026-12-21/recordings/scenario_2_bargein_and_zip_correction/full_call.wav) | [`transcript.txt`](./examples/live_demo_2026-12-21/recordings/scenario_2_bargein_and_zip_correction/transcript.txt)
- **Scenario 3 (Out-of-Scope Escalation & Phonetic Readback, 38.49s):** [`full_call.wav`](./examples/live_demo_2026-12-21/recordings/scenario_3_unsupported_zip_and_escalation/full_call.wav) | [`transcript.txt`](./examples/live_demo_2026-12-21/recordings/scenario_3_unsupported_zip_and_escalation/transcript.txt) | Ticket `TKT-KBPVUF` saved in **7.7 ms**
- **Scenario 4 (Safety Moderation & 4-Way Latency Benchmark):** [`moderation_results.json`](./examples/live_demo_2026-12-21/recordings/scenario_4_moderation_and_model_benchmark/moderation_results.json) (307 to 512 ms) | [`benchmark_results.json`](./examples/live_demo_2026-12-21/recordings/scenario_4_moderation_and_model_benchmark/benchmark_results.json) (0.002 ms deterministic vs. 680.5 ms `gemini-2.5-flash-lite` vs. 1,811.6 ms `gpt-4o-mini`)
- **Sanitized Logs & DB Output:** [`server_and_agent.log`](./examples/live_demo_2026-12-21/logs/server_and_agent.log) | [`db_snapshot.json`](./examples/live_demo_2026-12-21/db_snapshot.json)

All recordings, transcripts, and logs are scrubbed of API keys, credentials, and local paths; `.env` and database files are strictly excluded.

---

## Quick Start (Local / Docker)

1. Copy `.env.example` to `.env` and add your Twilio and model API keys:
   ```bash
   cp .env.example .env
   ```
2. Start the FastAPI server and PostgreSQL via Docker Compose:
   ```bash
   docker compose up --build
   ```
3. Run the unit test suite:
   ```bash
   python3 scripts/run_unit_tests.py
   ```
