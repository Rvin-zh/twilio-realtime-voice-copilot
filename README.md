# Twilio Real-Time Voice & Live Call Copilot Architecture (Sanitized Demo)

A sanitized, runnable reference implementation extracted from a private production Twilio voice-agent system. It demonstrates **Twilio Media Streams** (`WebSocket`), real-time audio handling, **fast-path sub-agents** (keeping heavy LLM work off the live call path), **live rolling transcript summarization**, **model latency benchmarking**, **deterministic tool execution**, **guardrails/moderation**, PostgreSQL persistence, and automated unit tests.

> **Note:** Client-specific branding, proprietary documents, uploaded media, and credentials have been stripped so the core Twilio + real-time AI architecture can be reviewed cleanly.

---

## Why This Architecture Fits Live Sales Call Coaching

Live sales reps need answers in **under 1–2 seconds** while a prospect is still talking—not 5–8 seconds later. Sending every live transcript chunk directly to a large frontier model introduces noticeable lag and unnecessary API spend.

This codebase demonstrates the core building blocks required for a **live B2B sales copilot** (such as dual-track Twilio calls with real-time pricing checks, objection cards, contract-term mismatch alerts, and post-call CRM logging):

| Capability in This Repo | File(s) | Direct Extension for a Live Sales Call Copilot |
|---|---|---|
| **Twilio Voice Webhook & Media Stream** | `app/main.py`, `scripts/update_twilio_webhook.py`, `scripts/debug_twilio.py` | Enable `track="both_tracks"` on Twilio `<Stream>` to stream **Customer (inbound)** and **Rep (outbound)** audio separately without speaker-diarization lag |
| **Real-Time Audio & Turn Pipeline** | `ai_agent/openai_realtime.py`, `ai_agent/gemini_config.py` | Pipe dual-track PCM/mulaw streams into streaming STT (e.g., Deepgram Nova-2/3) emitting speaker-tagged partials in ~250ms |
| **Fast-Path Sub-Agent & Latency Benchmarks** | `ai_agent/proposer.py`, `scripts/compare_proposer_models.py` | Route live pricing checks & objection suggestions to low-latency models (**Gemini Flash / Claude Haiku / GPT-4o-mini**) + deterministic approved-sheet lookup instead of blocking on a heavyweight model |
| **Rolling Transcript Summarizer** | `ai_agent/summarizer.py` | Maintain compact live call state during the call and emit a structured post-call summary + disposition JSON straight to the CRM webhook/API |
| **Deterministic Tool & Policy Guards** | `ai_agent/tool_registry.py`, `ai_agent/tools.py`, `ai_agent/moderation.py` | Compare rep-quoted rates, speeds, install fees, and contract terms against approved pricing tables and trigger instant visual mismatch alerts |
| **Persistence, Docker & Unit Tests** | `app/db.py`, `app/models.py`, `Dockerfile`, `docker-compose.yml`, `scripts/run_unit_tests.py` | Store call logs, pricing sheets, alert history, and CRM sync status with reproducible Docker deployment and automated regression tests |

---

## Architecture Overview

```text
Twilio Live Call (Dual Track: Customer + Sales Rep)
        │
        ▼  WebSocket (/twilio/stream)
FastAPI Real-Time Gateway (app/main.py)
        │
        ├──► Streaming Dual-Channel STT (Customer / Rep speaker tags)
        │
        ├──► Fast-Path Coaching Engine (Sub-second UI updates)
        │      ├── Deterministic Approved Pricing & Contract Sheet Lookup
        │      ├── Term-Mismatch Detector (flags off-sheet quotes immediately)
        │      └── Fast Model (Gemini Flash / Claude Haiku) -> Objection & Pricing Cards
        │
        └──► Post-Call Pipeline (ai_agent/summarizer.py)
               ├── Structured Call Summary, Quoted Terms & Next Steps
               └── CRM API / Webhook Logger + PostgreSQL Audit Trail
```

See [ARCHITECTURE.md](./ARCHITECTURE.md) for latency budgets, model-tier trade-offs (fast models vs heavyweight Claude Sonnet on live calls), and pilot rollout details.

---

## Repository Layout

```text
app/
  main.py              FastAPI server, /twilio/voice TwiML webhook, /twilio/stream WebSocket
  db.py, models.py     PostgreSQL + SQLAlchemy 2.0 session & schema layer
  config.py            Environment-driven configuration
  seed.py              Sample synthetic database seeder
ai_agent/
  openai_realtime.py   Real-time WebSocket audio session & tool-call loop
  proposer.py          Low-latency sub-agent for structured real-time recommendations
  summarizer.py        Rolling live call summarizer & structured output extractor
  tool_registry.py     Typed tool definitions and schema contracts
  tools.py             Deterministic backend tool handlers
  moderation.py        Safety & policy guardrails
  gemini_config.py     Fast-model (Gemini Flash) client configuration
scripts/
  compare_proposer_models.py   Side-by-side latency & quality benchmark across models
  debug_twilio.py              Twilio webhook & call-log diagnostics
  update_twilio_webhook.py     Programmatic Twilio webhook configuration
  run_unit_tests.py            Automated unit test runner
```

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
