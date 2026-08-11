# Aotearoa Travel

An AI-powered New Zealand travel marketplace: travellers plan and book trips through a Claude-powered AI concierge, travel agents list and sell packages, influencers earn referral commission, and platform staff run the whole thing from an admin dashboard.

This repository is also a build-in-public learning log — commits and `docs/` explain *why* a decision was made, not just what changed, since the project doubles as a way to learn full-stack development, security practice, and Agile process while building something real.

## What's built so far

- **AI concierge** — a Claude-powered chat that plans NZ trips: real flight/hotel search, live weather/currency/attractions/events via a Model Context Protocol (MCP) server, and recommendations pulled from the platform's own bookable package marketplace.
- **Traveller experience** — search, book, manage trips, wallet payments, consultation requests with travel agents, forgot-password flow.
- **Agent marketplace** — agent profiles, package listings with day-by-day itineraries, booking management, consultancy requests, commission-based payouts.
- **Influencer program** — referral codes, commission tracking, payout requests.
- **Admin dashboard** — traveller/agent/influencer management, approvals, wallet top-up reconciliation, payout processing, content (blog) CMS, review moderation, task assignment.
- **Wallet system** — internal ledger for bookings, consultations, refunds, and payouts (no real payment gateway yet — see [Current limitations](#current-limitations)).

## Tech stack

| Layer | Choice |
|---|---|
| Backend | Python, FastAPI |
| Database | PostgreSQL |
| AI | Claude (Anthropic API) + a custom MCP server for live travel data |
| Frontend (current) | Server-rendered HTML/CSS/vanilla JS |
| Frontend (in progress) | Migrating to React/Next.js — see the Phase 2 roadmap in `docs/` |
| Auth | JWT, separate token types for travellers/agents/staff |

## Project structure

```
backend/     FastAPI application, MCP data server, booking/lead-scoring helpers
frontend/    HTML/CSS/JS pages (traveller, agent, influencer, and staff surfaces)
docs/        Project log, architecture notes, and the ongoing roadmap
```

## Local development

> Local dev setup (Docker-based) is being finalized — this section will be filled in as that lands. Until then, see `docs/PROJECT_LOG.md` for how the app currently runs.

## Current limitations

Documented honestly, not hidden:

- No real payment gateway yet — wallet is an internal ledger with manual bank-transfer reconciliation.
- No native mobile app yet — web-first by design, mobile is a planned later phase.
- Security hardening (secrets management, rate limiting, TLS, a proper edge/WAF layer) is in progress — see `docs/PROJECT_LOG.md` for what's been found and fixed so far.

## Documentation

- [`docs/PROJECT_LOG.md`](docs/PROJECT_LOG.md) — the full build history: what was built, why, what broke and how it was fixed, verified live at each step.
