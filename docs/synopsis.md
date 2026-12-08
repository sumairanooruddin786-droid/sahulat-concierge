# Synopsis: Sahulat Concierge

**Problem.** A household that wants an AC fixed, a doctor visit and a refund today has to use separate screens, remember policies, and trust an app with their money. Chatbots that can "book" often claim success without doing it, or act without asking.

**Audience.** Karachi households (English, Roman Urdu, Urdu speakers) using Sahulat; secondarily Sahulat's support team, who receive complaints as tickets.

**Approach.** An orchestrator (small Llama 3.1 8B router with a keyword fallback) routes each message to one of three specialists on Llama 3.3 70B with tool calling: Home Services (home, tutors, bills), Health Appointments, Policy & Support. Tools search providers, check availability, propose bookings/cancellations/reschedules, retrieve policy text (TF-IDF over the FAQ) and escalate to humans. LLM tools can only *propose*; a code-level confirmation gate performs bookings and the simulated wallet charge after an explicit "yes" or a Confirm click. Guardrails: spend limit per session, ownership checks, prompt-injection blocking, PII-free logs, refusal of out-of-scope requests. State (history, preferences, bookings, tickets, traces) lives in SQLite and survives restarts.

**Success criteria.**
1. 0 bookings or charges without explicit confirmation (checked in tests and eval S1, S2, S7).
2. Policy answers grounded in retrieved text; no invented policies (eval S3).
3. 10-scenario eval pass rate of at least 80% on the real LLM, reported with latency and cost.
4. Every agent step and tool call visible in the UI trace; no PII in logs.
5. Booking, wallet, memory and tickets persist across an app restart.
