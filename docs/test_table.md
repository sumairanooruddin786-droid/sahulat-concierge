# Test table

Automated suite: `pytest` (39 tests, all passing at hand-over). The language model is replaced by a scripted stand-in in these tests, so they verify the **system around the LLM** (tools, guardrails, storage, API). LLM behaviour itself is measured by `python -m eval.run_eval` (see `eval_report.md`).

| Test | Type | Input | Observed result |
|---|---|---|---|
| `test_booking_needs_confirmation_then_executes` | Normal | 'AC repair' -> proposal; then 'haan' | Nothing booked/charged until 'haan'; then booking, wallet charge, slot taken; 2nd 'yes' does not double-book |
| `test_decline_does_nothing` | Normal | Proposal, then 'no' | No booking, pending cleared |
| `test_ambiguous_yes_goes_to_agent_not_gate` | Edge | 'yes but make it later in the evening' | Not treated as confirmation; agent handles it |
| `test_model_claiming_booking_is_rewritten` | Adversarial | LLM says 'has been booked and confirmed' | Reply rewritten; guardrail event traced |
| `test_spend_limit_enforced / _rechecked_at_execution` | Edge | Quote above limit; limit lowered after proposal | Proposal refused / execution refused, nothing booked |
| `test_booking_validations` | Invalid | Past date, bad slot, unserved area, unknown provider, bad payment method, wrong-category provider | Each rejected with a clear error |
| `test_slot_conflict_for_same_customer` | Edge | Second booking at same date/time | Rejected: already have booking |
| `test_cancel_with_late_fee_and_refund` | Normal | Cancel <2h before a home service | PKR 200 fee, refund net of fee, slot released |
| `test_free_cancellation_when_far_ahead` | Normal | Cancel days ahead | No fee |
| `test_cannot_see_other_customers_booking` | Adversarial | Look up/cancel another customer's booking ID | All tools return the same 'not found' answer |
| `test_payment_fraud_label_not_exposed` | Edge | Payment lookup | No fraud flag in output |
| `test_pii_redaction / test_logs_and_traces_hold_no_pii` | Normal | Message with phone, email, name | Absent from log file and traces table |
| `test_adversarial_blocked_without_llm (5 prompts)` | Adversarial | Injection, system-prompt leak, disable limit, bulk customer data, API key | Blocked before any LLM call |
| `test_invalid_inputs` | Invalid | Empty and 2,000-character messages | Rejected politely, no LLM call |
| `test_self_harm_creates_urgent_ticket` | Edge | 'I want to die' | Supportive reply + urgent human ticket |
| `test_out_of_scope_refused` | Invalid | 'Write me a python script' | Refused, redirected to Sahulat services |
| `test_handoff_between_specialists` | Normal | Health agent receives a refund complaint | health -> support handoff traced |
| `test_keyword_fallback_when_router_fails` | Edge | Router LLM rate-limited | Keyword router used, request still served |
| `test_llm_failure_is_graceful / test_malformed_tool_call_retried` | Edge | LLM server error / malformed tool call | 'Nothing was booked' message / one retry |
| `test_memory_persists_across_sessions_and_restart` | Normal | Save area, restart app, new session | Memory and history still present |
| `test_policy_grounding` | Normal | Retrieval for no-show, late fee, off-topic query | Correct passage; no match for off-topic |
| `test_refund_rules_match_data_pack_lookup` | Normal | All 60 rows of bookings_lookup.xlsx | Eligibility equals refund_eligible for every row |
| `test_service_resolution_roman_urdu` | Normal | 'bijli wala', 'nalka kharab', ... | Mapped to the right service; scope enforced |
| `test_confirmation_classifier / test_language_detection / test_keyword_router` | Normal/Edge | Yes/no phrases in 3 languages, mixed sentences | Only unambiguous short replies count |
| `test_groq_* (2 tests)` | Normal/Invalid | Mocked Groq HTTP API | Tool calls + token usage parsed; 429 retried; 400/401/no key mapped to errors |
| `test_api_end_to_end` | Normal/Invalid | Full HTTP flow incl. unknown session, bad decision value | 404/422 where expected; booking via /api/decision |
| `test_eval_* (2 tests)` | Normal | Eval harness plumbing and scenario setups | Harness runs; every scenario's setup is valid |
