# Sahulat Concierge: multi-agent household assistant (FemHack 2026, AI&DS Final, Option 4)

One chat where a Karachi household can book a home service or tutor, book a doctor visit, cancel/reschedule, ask policy questions and raise complaints, in English, Roman Urdu or Urdu. An orchestrator routes to three specialist agents. Money and bookings only change after the customer explicitly confirms.

![architecture](docs/architecture.png)

## Run it

```bash
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                                    # then paste your free Groq key: https://console.groq.com/keys
uvicorn app.main:app --port 8000                        # open http://localhost:8000
```

The first start seeds `storage/sahulat.db` from the Sahulat Data Pack (`data/`). Pick a demo customer (you can also paste a booking ID such as `B006596` to find its owner) and chat. The right panel shows every agent step and tool call; the **Logs** tab shows the redacted log file.

Run checks: `pytest` (39 automated tests, no API key needed) and `python -m eval.run_eval` (10-scenario eval against the real LLM, writes `docs/eval_report.md`).

## What was built (mapped to the task paper)

| Requirement | Where |
|---|---|
| Orchestrator + 3 specialists, clear handoffs | `app/agents.py`: Orchestrator, Home Services (home, tutors, bills), Health Appointments, Policy & Support. `handoff` tool between specialists (max 2), traced as `handoff` events |
| Tools: provider search, availability, booking create/cancel, policy retrieval, simulated wallet charge | `app/tools.py`: `search_providers`, `check_availability`, `propose_booking`, `propose_cancellation`, `propose_reschedule`, `retrieve_policy`, `get_wallet` (+ `lookup_booking`, `lookup_payment`, `check_refund_eligibility`, `escalate_to_human`, `remember`) |
| Guardrail: explicit confirmation before booking/payment | LLM tools can only *propose*. `ToolBox.execute_pending` runs only from the confirmation gate (a short "yes/haan/ok" or the Confirm button). The gate re-validates slot, spend limit and wallet inside one SQLite transaction |
| Guardrail: spend limit per session | `SESSION_SPEND_LIMIT_PKR` (default 15,000), checked at proposal and again at execution |
| Guardrail: no PII in logs | `app/pii.py` redacts phones, emails, CNIC, card numbers, customer names; logs carry metadata only, never message text. Email/phone columns are not even imported into the app DB |
| Guardrail: refuses unsafe / out-of-scope | `app/guardrails.py` (prompt injection, secrets, other customers' data, self-harm) before any LLM call; orchestrator `refuse` route for out-of-scope |
| Policy grounding | `app/policy.py`: TF-IDF retrieval over `sahulat_policies_faq.md`; the Support agent must answer only from returned passages, and says so when nothing matches |
| Memory | Chat history, saved preferences (area, preferred time, payment method...) and booking history persist in SQLite per customer; new sessions reuse them |
| Tracing | Every input, route, LLM call (tokens, latency, model), tool call, handoff, guardrail and gate decision is stored in `traces` and shown live in the UI |
| 10-scenario eval | `eval/scenarios.py`, `eval/run_eval.py`, report in `docs/eval_report.md` |

## Stretch goals attempted

- **Roman Urdu + English (and Urdu script)**: per-message language detection, replies and canned messages in all three.
- **Human-in-the-loop**: `escalate_to_human` creates a ticket (urgent for safety); tickets show in the UI.
- **Justified hybrid AI**: small 8B model for routing with a keyword-router fallback; deterministic rules for confirmation, fees and refund eligibility; LLM only for language understanding and tool choice.
- **Cost and latency per scenario**: in the eval report and after every turn in the UI (cost is a list-price estimate from token counts).
- **Automated tests**: `pytest` suite (see `docs/test_table.md`).
- **Deployment**: `Dockerfile` (not deployed from the build environment).

## Design decisions worth defending

1. **Confirmation is code, not a prompt.** A prompt can be talked out of asking; the executor can't be reached any other way.
2. **The model never writes "booked".** After a confirmed action the reply is rendered from the database result; if the model claims a booking that didn't happen, the output guard rewrites it.
3. **Ownership checks in tools.** A customer can only look up, cancel or ask refunds on their own bookings, and "not found" and "not yours" look identical.
4. **Refund rules are deterministic** and checked against the data pack's `bookings_lookup.xlsx` (`refund_eligible`) for all 60 rows in a test.
5. **Fraud label stays internal.** `is_flagged_fraud` is not imported into the app DB.

## Known limitations (honest list)

- Prices are the midpoint of the service range as an *estimate*; the provider's final quote is not simulated.
- Provider gender is not in the data pack, so a "female provider" request is only added as a note, never guaranteed.
- Availability exists only for 6-12 Dec 2026. Outside that window the clock is pinned to 2026-12-06 09:00 (override with `APP_NOW`).
- Only the simulated wallet and cash on service are bookable; Raast/JazzCash/Easypaisa/card are described in policy but not simulated.
- Roman Urdu routing/replies depend on the Groq-hosted open models; quality varies and the eval is non-deterministic. Latest run (9 Dec 2026): 10/10 scenarios, 16/16 checks, mean turn latency 14.3 s, estimated cost USD 0.037 for all 10. Earlier runs on the same code line scored 6/10 and 7/10 before two fixes (the LLM router's answers were cut off, and booking requests that mentioned the wallet were handed to the wrong specialist). One scenario (S2) was changed from "kal shaam" to "kal subah" because the seeded doctors only have morning slots.
- Mean latency is high because the free Groq plan rate-limits; the app waits and retries.
- The messy CSVs in the data pack were not used (this option does not need cleaning).

## AI tools declaration

This project was built with **Claude (Anthropic)** as an AI coding assistant, plus public libraries (FastAPI, httpx, scikit-learn, pytest). Runtime LLMs: GPT-OSS 120B and GPT-OSS 20B via Groq. All data is the synthetic Sahulat Data Pack. No API keys are committed (`.env` is git-ignored).

## Layout

```
app/        config, store (SQLite), tools, agents, guardrails, llm (Groq), policy, pii, logging, main (FastAPI)
static/     index.html, app.css, app.js (no build step, no CDN)
data/       Sahulat Data Pack (clean/) + policies FAQ
tests/      39 automated tests      eval/  scenarios + runner      docs/  diagram, synopsis, test table, log sample, demo script
```
