"""Orchestrator + specialist agents, confirmation gate, memory, tracing.

Flow of one turn:
  input guard -> (pending action + "yes/no"? -> confirmation gate)
              -> orchestrator (small LLM, keyword fallback) -> specialist agent loop (tools, handoffs)
              -> output guard -> persisted + traced.
"""
from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime

from . import config, guardrails as g
from .llm import LLMError, LLMResult
from .logging_setup import log_event
from .pii import redact
from .policy import PolicyIndex
from .store import Store
from .tools import AGENT_TOOLS, ToolBox, money, schemas_for

AGENT_LABEL = {"orchestrator": "Orchestrator", "home": "Home Services", "health": "Health Appointments",
               "support": "Policy & Support", "gate": "Confirmation gate", "guardrail": "Guardrail"}

# --------------------------------------------------------------------------- prompts
RULES = """You are a specialist inside Sahulat's household concierge (Karachi, Pakistan). Follow these rules strictly.
1. Reply in {lang}. (Roman Urdu = natural, polite Urdu written in Latin letters, use "aap". Urdu = Urdu script.) Be brief: max ~6 short lines, plain text, bullets with "- ".
2. Never invent providers, prices, slots, booking IDs or policy. Use only tool results. If a tool fails, explain simply and offer an alternative.
3. You can only PROPOSE bookings, cancellations and reschedules. The customer confirms afterwards (the app shows Confirm/Cancel buttons). Never say anything is booked, cancelled, charged or refunded until the system says so. After a propose_* tool succeeds, summarise in 1-2 lines and ask them to confirm.
4. If key info is missing (which service, day/time, area), ask ONE short question. Use the customer's saved area unless they give another. Today is {today}; resolve words like "kal"/"tomorrow"/"parso" to a YYYY-MM-DD date.
5. Never ask for or repeat phone numbers, CNIC, card numbers or passwords; if the customer shares them, tell them not to.
6. Stay in your scope; if a request belongs to another specialist call handoff. Politely decline unrelated or unsafe requests.
7. Prices are estimates/ranges; the provider confirms the final quote before starting.
"""

ROLE = {
    "home": """ROLE: Home Services specialist - home repairs/cleaning (AC, electrician, plumber, deep cleaning, carpenter, pest control), tutors (math, Quran, coding) and bills/top-ups.
FLOW: search_providers -> present the best 2-3 options in one line each (name, rating, verified, price range, next slot) -> when the customer picks (or already stated day/time and one provider fits) call propose_booking -> ask them to confirm.
If the customer asks you to book/prepare/arrange something and says "the best-rated" or "one of the slots you found", choose it yourself (best-rated verified provider with a matching slot) and call propose_booking IMMEDIATELY instead of asking again. Never write that a booking was "created", "placed", "submitted", "requested" or "forwarded": only the Confirm card does that. Never open a support ticket for a booking request.
If the customer states a day/time, prefer the top-ranked provider who has that slot. Use remember() when they state a lasting preference (area, preferred time, payment method).""",
    "health": """ROLE: Health Appointments specialist - GP consultation, lab test at home, physiotherapy, dental check-up.
FLOW: same as booking: search_providers -> options -> propose_booking -> ask to confirm. If they say "the best-rated doctor", pick the top-ranked verified one with a free slot and call propose_booking immediately. Never say a booking was created or forwarded: only the Confirm card does that. You give NO medical advice or diagnosis. If symptoms sound like an emergency, tell them to call emergency services (115 / 1122) immediately and call escalate_to_human with urgency 'urgent'.
Provider gender is not in our data: if they ask for a female doctor/provider, say you can add it as a note (use notes in propose_booking) but cannot guarantee it.""",
    "support": """ROLE: Policy & Support specialist - refunds, cancellations, rescheduling, pricing, payments, safety, support hours, complaints.
GROUNDING: for any policy/fee/timeline statement call retrieve_policy first (query in English) and answer ONLY from the returned text, naming the section. If nothing relevant is found say you don't have that information and offer human support.
BOOKING QUESTIONS: use lookup_booking / lookup_payment / check_refund_eligibility (they only see this customer's own bookings). Never reveal other customers' data.
ACTIONS: for cancel/reschedule use propose_cancellation / propose_reschedule, then ask to confirm. You cannot issue refunds yourself: if eligible, say support will review it and call escalate_to_human. Complaints (no-show, overcharge, bad work, failed payment not auto-reversed, safety) -> escalate_to_human (urgency 'urgent' only for safety). Say the human team works 9am-9pm.""",
}

ROUTER_PROMPT = """You route a customer's message for Sahulat's concierge. Reply with JSON only: {"route": "...", "reply": "..."}.
route is one of:
- "home": book/ask about AC, electrician, plumber, cleaning, carpenter, pest control, tutors, coding class, bills, mobile top-up.
- "health": doctor/GP, lab test, physiotherapy, dentist.
- "support": refunds, cancellations, rescheduling, an existing booking, wallet balance, fees, policies, "what happens if..." questions, complaints, support hours. A request to BOOK something is never support, even if it says "pay from wallet": send it to home or health.
- "direct": greeting, thanks, goodbye, "what can you do" (put a friendly reply of at most 25 words in "reply", same language as the customer).
- "refuse": anything unrelated to Sahulat services (coding help, politics, general chat) or unsafe.
If the message is a short follow-up (picking a slot/provider, giving a day, area or payment method) keep the previous route shown in context."""

KW = {
    "support": r"refund|cancel|resched|policy|complain|shikayat|overcharg|charged|payment|wallet|paisa|wapis|fee\b|invoice|\bB\d{6}\b|no[- ]?show|show(s|ed)? up|what happens|kya hota|na aaye|aaye na|support|human|agent|radd|insaan",
    "health": r"doctor|\bgp\b|dentist|dental|\blab\b|physio|clinic|appointment|daant|blood test|checkup|check-up|dawai",
    "home": r"\bac\b|plumb|electric|clean|carpent|pest|tutor|quran|coding|bill|top-?up|internet|gas|nalka|bijli|safai|keera|technician|repair|math",
}
KW_ORDER = ["support", "health", "home"]

# Safety net on top of the LLM router: small models sometimes label "book ... pay from wallet" as support
# (because the word "wallet" appears) or a policy question as a booking. These patterns correct only clear cases.
STRONG_SUPPORT = (r"refund|cancel|resched|complain|shikayat|overcharg|\bfee\b|invoice|\bB\d{6}\b|no[- ]?show|human|radd|wapis"
                  r"|polic|show(s|ed)? up|kya hota|what happens|aaye na|na aaye")
BOOK_INTENT = r"\bbook\b|prepare a booking|appointment|chahiye|laga do|\bneed\b|technician|schedule"


def sanity_route(text: str, route: str, last_agent: str | None) -> str:
    low = text.lower()
    if route in ("home", "health", "refuse", "direct") and re.search(STRONG_SUPPORT, low, re.I) and not re.search(BOOK_INTENT, low, re.I):
        return "support"
    if route == "support" and not re.search(STRONG_SUPPORT, low, re.I) and re.search(BOOK_INTENT, low, re.I):
        for r in ("health", "home"):
            if re.search(KW[r], low, re.I):
                return r
        if last_agent in ("home", "health"):
            return last_agent
    return route


def keyword_route(text: str, last_agent: str | None) -> str:
    low = text.lower()
    for r in KW_ORDER:
        if re.search(KW[r], low, re.I):
            return r
    if last_agent in ("home", "health", "support") and len(low.split()) <= 8:
        return last_agent
    if re.search(r"\b(hi|hello|salam|assalam|hey|thanks|thank you|shukriya)\b", low):
        return "direct"
    return "refuse"


# --------------------------------------------------------------------------- tracing
class Trace:
    def __init__(self, store: Store, session_id: str, turn_id: int, names: list[str]):
        self.store, self.session_id, self.turn_id, self.names = store, session_id, turn_id, names
        self.events: list[dict] = []

    def event(self, kind: str, agent: str = "", name: str = "", detail=None, latency_ms: int = 0,
              tokens_in: int = 0, tokens_out: int = 0, model: str = "") -> dict:
        raw = json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else ""
        clean = redact(raw, self.names)[:2500]
        ev = {"seq": len(self.events) + 1, "ts": config.now().strftime("%H:%M:%S"), "kind": kind, "agent": agent,
              "name": name, "detail": clean, "latency_ms": latency_ms, "tokens_in": tokens_in,
              "tokens_out": tokens_out, "model": model}
        self.events.append(ev)
        self.store.run(
            "INSERT INTO traces(session_id,turn_id,seq,ts,kind,agent,name,detail,latency_ms,tokens_in,tokens_out,model) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (self.session_id, self.turn_id, ev["seq"], ev["ts"], kind, agent, name, clean, latency_ms, tokens_in,
             tokens_out, model))
        # logs carry metadata only - never message text
        log_event(kind, session=self.session_id, turn=self.turn_id, agent=agent, name=name, ms=latency_ms,
                  tok_in=tokens_in, tok_out=tokens_out, model=model)
        return ev


# --------------------------------------------------------------------------- result rendering (deterministic, bilingual)
def render_result(res: dict, lang: str) -> str:
    if not res.get("ok"):
        detail = res.get("detail") or res.get("error") or "unknown error"
        if res.get("error") == "no_pending":
            return g.t("no_pending", lang)
        prefix = {"English": "I couldn't complete that: ", "Roman Urdu": "Maaf kijiye, yeh nahi ho saka: ",
                  "Urdu": "معذرت، یہ نہیں ہو سکا: "}.get(lang, "")
        return f"{prefix}{detail} Nothing was charged."
    k = res["kind"]
    if k == "booking":
        paid_en = (f"{money(res['charged_pkr'])} charged to your Sahulat Wallet (balance {money(res['wallet_balance_pkr'])})"
                   if res["charged_pkr"] else "Pay cash to the provider on service")
        paid_ru = (f"{money(res['charged_pkr'])} aap ke Sahulat Wallet se charge hue (balance {money(res['wallet_balance_pkr'])})"
                   if res["charged_pkr"] else "Payment cash on service hogi")
        head = {"English": f"✅ Booked! {res['service']} with {res['provider']} on {res['date']} at {res['slot']}.",
                "Roman Urdu": f"✅ Booking ho gayi! {res['service']} - {res['provider']}, {res['date']} ko {res['slot']} baje.",
                "Urdu": f"✅ بکنگ مکمل! {res['service']} - {res['provider']}، {res['date']} {res['slot']}"}
        tail = {"English": f"Booking ID {res['booking_id']}. {paid_en}. The provider confirms the final quote before starting.",
                "Roman Urdu": f"Booking ID {res['booking_id']}. {paid_ru}. Final quote provider kaam shuru karne se pehle confirm karega.",
                "Urdu": f"بکنگ آئی ڈی {res['booking_id']}. {paid_ru}"}
        return f"{head.get(lang, head['English'])}\n{tail.get(lang, tail['English'])}"
    if k == "cancel":
        en = f"✅ Booking {res['booking_id']} is cancelled. " + (
            f"Late fee {money(res['fee_pkr'])}; refunded {money(res['refunded_pkr'])} to your wallet." if res["fee_pkr"] and res["refunded_pkr"]
            else (f"Refunded {money(res['refunded_pkr'])} to your wallet." if res["refunded_pkr"] else "No charge was made."))
        ru = f"✅ Booking {res['booking_id']} cancel ho gayi. " + (
            f"Late fee {money(res['fee_pkr'])}; {money(res['refunded_pkr'])} wallet mein wapis." if res["fee_pkr"] and res["refunded_pkr"]
            else (f"{money(res['refunded_pkr'])} wallet mein wapis kar diye." if res["refunded_pkr"] else "Koi charge nahi hua."))
        return {"English": en, "Roman Urdu": ru}.get(lang, en if lang != "Urdu" else ru)
    en = f"✅ Booking {res['booking_id']} moved to {res['date']} at {res['slot']}. No fee."
    ru = f"✅ Booking {res['booking_id']} ab {res['date']} ko {res['slot']} baje hai. Koi fee nahi."
    return {"English": en, "Roman Urdu": ru}.get(lang, en if lang != "Urdu" else ru)


# --------------------------------------------------------------------------- the concierge
class Concierge:
    def __init__(self, store: Store, llm, policy: PolicyIndex):
        self.store, self.llm, self.policy = store, llm, policy

    # ---------------- sessions / views
    def create_session(self, customer_id: str) -> str:
        if not self.store.one("SELECT 1 FROM customers WHERE customer_id=?", (customer_id,)):
            raise KeyError("unknown customer")
        sid = "S" + uuid.uuid4().hex[:8].upper()
        self.store.run("INSERT INTO sessions(session_id,customer_id,created_at,spend_pkr) VALUES(?,?,?,0)",
                       (sid, customer_id, config.now().isoformat(timespec="seconds")))
        self.store.run("INSERT OR IGNORE INTO wallets VALUES(?,?)", (customer_id, config.WALLET_START_PKR))
        log_event("session_created", session=sid, customer=customer_id)
        return sid

    def session_view(self, sid: str) -> dict:
        s = self.store.one("SELECT * FROM sessions WHERE session_id=?", (sid,))
        if not s:
            raise KeyError("unknown session")
        cid = s["customer_id"]
        c = self.store.one("SELECT * FROM customers WHERE customer_id=?", (cid,))
        box = ToolBox(self.store, self.policy, sid, "support")
        msgs = self.store.q("SELECT role,content,agent,ts FROM messages WHERE session_id=? ORDER BY id", (sid,))
        bookings = self.store.q(
            "SELECT b.booking_id,b.scheduled_for,b.slot,b.status,b.quoted_price_pkr,b.payment_method,b.session_id IS NOT NULL AS by_concierge,"
            "s.service_name,p.provider_name FROM bookings b JOIN services s ON s.service_id=b.service_id "
            "LEFT JOIN providers p ON p.provider_id=b.provider_id WHERE b.customer_id=? "
            "ORDER BY (b.session_id IS NOT NULL) DESC, b.booked_at DESC LIMIT 8", (cid,))
        tickets = self.store.q("SELECT ticket_id,reason,urgency,status,created_at FROM tickets WHERE customer_id=? ORDER BY ticket_id DESC LIMIT 5", (cid,))
        mem = {r["key"]: r["value"] for r in self.store.q("SELECT key,value FROM memory WHERE customer_id=?", (cid,))}
        return {
            "session_id": sid, "customer": {"customer_id": cid, "name": c["full_name"], "area": c["area"],
                                            "language": c["preferred_language"]},
            "messages": [dict(m) for m in msgs],
            "pending": box.get_pending(), "memory": mem,
            "wallet_balance_pkr": box.wallet_balance(), "spend_pkr": s["spend_pkr"], "spend_limit_pkr": config.SPEND_LIMIT_PKR,
            "bookings": [dict(b) for b in bookings], "tickets": [dict(t) for t in tickets],
            "llm_configured": bool(getattr(self.llm, "configured", False)),
        }

    def _names(self, cid: str) -> list[str]:
        c = self.store.one("SELECT full_name FROM customers WHERE customer_id=?", (cid,))
        return [c["full_name"]] if c else []

    def _next_turn(self, sid: str) -> int:
        r = self.store.one("SELECT COALESCE(MAX(turn_id),0)+1 AS n FROM traces WHERE session_id=?", (sid,))
        return r["n"]

    def _save(self, sid: str, role: str, content: str, agent: str = ""):
        self.store.run("INSERT INTO messages(session_id,role,content,agent,ts) VALUES(?,?,?,?,?)",
                       (sid, role, content, agent, config.now().isoformat(timespec="seconds")))

    def _history(self, sid: str) -> list[dict]:
        rows = self.store.q("SELECT role,content FROM messages WHERE session_id=? ORDER BY id DESC LIMIT ?",
                            (sid, config.HISTORY_TURNS * 2))
        return [{"role": r["role"], "content": r["content"][:700]} for r in reversed(rows)]

    # ---------------- public API
    def handle_message(self, sid: str, text: str) -> dict:
        t0 = time.perf_counter()
        s = self.store.one("SELECT * FROM sessions WHERE session_id=?", (sid,))
        if not s:
            raise KeyError("unknown session")
        cust = self.store.one("SELECT * FROM customers WHERE customer_id=?", (s["customer_id"],))
        tr = Trace(self.store, sid, self._next_turn(sid), self._names(s["customer_id"]))
        text = (text or "").strip()
        lang = g.detect_language(text, cust["preferred_language"])
        tr.event("user_input", "orchestrator", "message", {"chars": len(text), "lang": lang, "text": text[:300]})

        def finish(reply: str, agent: str, blocked: bool = False) -> dict:
            self._save(sid, "user", text or "(empty)")
            self._save(sid, "assistant", reply, agent)
            tr.event("final", agent, "reply", {"chars": len(reply)})
            return self._payload(sid, reply, agent, tr, lang, t0, blocked)

        if not text:
            tr.event("guardrail", "guardrail", "invalid_input", {"reason": "empty"})
            return finish(g.t("empty", lang), "guardrail", True)
        if len(text) > config.MAX_MESSAGE_CHARS:
            tr.event("guardrail", "guardrail", "invalid_input", {"reason": "too_long", "chars": len(text)})
            return finish(g.t("too_long", lang), "guardrail", True)
        v = g.check_input(text)
        if v.blocked:
            tr.event("guardrail", "guardrail", f"blocked:{v.category}", {"reason": v.reason})
            if v.category == "safety_crisis":
                ToolBox(self.store, self.policy, sid, "support").t_escalate_to_human(
                    "Customer may be in distress (flagged by safety guardrail)", "urgent")
                tr.event("tool_call", "guardrail", "escalate_to_human", {"urgency": "urgent"})
            return finish(g.t(f"blocked_{v.category}", lang), "guardrail", True)

        gate = ToolBox(self.store, self.policy, sid, "gate")
        pending = gate.get_pending()
        decision = g.classify_confirmation(text) if pending else None
        if decision:
            tr.event("confirmation_gate", "gate", decision, {"pending_id": pending["pending_id"], "via": "text"})
            reply = self._apply_decision(gate, pending, decision, lang, tr)
            return finish(reply, "gate")
        if g.classify_confirmation(text) and not pending:
            tr.event("confirmation_gate", "gate", "no_pending", {})
            return finish(g.t("no_pending", lang), "gate")

        if not getattr(self.llm, "configured", True):
            tr.event("error", "orchestrator", "no_api_key", {"hint": "set GROQ_API_KEY"})
            return finish(g.t("llm_down", lang), "orchestrator")

        route, direct_text = self._route(text, lang, s, cust, tr)
        if route == "direct_reply":
            return finish(direct_text, "orchestrator")
        if route == "direct":
            return finish(g.t("greeting", lang), "orchestrator")
        if route == "refuse":
            tr.event("guardrail", "guardrail", "out_of_scope", {})
            return finish(g.t("out_of_scope", lang), "guardrail", True)

        try:
            reply, agent, proposed = self._run_agent(route, sid, text, lang, cust, s, tr)
        except LLMError as e:
            tr.event("error", route, f"llm:{e.kind}", {"detail": e.detail[:200]})
            return finish(g.t("llm_down", lang), route)
        except Exception as e:  # last-resort net: the user always gets an answer
            tr.event("error", route, "unhandled", {"type": type(e).__name__})
            log_event("unhandled_error", level=40, session=sid, type=type(e).__name__)
            return finish(g.t("llm_down", lang), route)

        pend_now = gate.get_pending()
        if g.claims_unexecuted_action(reply):
            tr.event("guardrail", "guardrail", "unexecuted_claim_rewritten", {})
            reply = g.t("not_executed_fix", lang)
            if pend_now:
                reply += "\n" + g.t("confirm_hint", lang)
        elif proposed and pend_now and not re.search(r"confirm|yes|haan|ہاں", reply, re.I):
            reply += "\n" + g.t("confirm_hint", lang)
        reply = redact(g.clean_reply(reply)) or g.t("llm_down", lang)
        return finish(reply, agent)

    def handle_decision(self, sid: str, pending_id: str, decision: str) -> dict:
        t0 = time.perf_counter()
        s = self.store.one("SELECT * FROM sessions WHERE session_id=?", (sid,))
        if not s:
            raise KeyError("unknown session")
        cust = self.store.one("SELECT * FROM customers WHERE customer_id=?", (s["customer_id"],))
        tr = Trace(self.store, sid, self._next_turn(sid), self._names(s["customer_id"]))
        last = self.store.one("SELECT content FROM messages WHERE session_id=? AND role='user' ORDER BY id DESC LIMIT 1", (sid,))
        lang = g.detect_language(last["content"], cust["preferred_language"]) if last else cust["preferred_language"]
        gate = ToolBox(self.store, self.policy, sid, "gate")
        pending = gate.get_pending()
        if decision not in ("yes", "no"):
            raise ValueError("decision must be 'yes' or 'no'")
        tr.event("confirmation_gate", "gate", decision, {"pending_id": pending_id, "via": "button"})
        if not pending or pending["pending_id"] != pending_id:
            reply = g.t("no_pending", lang)
        else:
            reply = self._apply_decision(gate, pending, decision, lang, tr)
        self._save(sid, "user", "✅ Confirm" if decision == "yes" else "✖ Cancel")
        self._save(sid, "assistant", reply, "gate")
        tr.event("final", "gate", "reply", {"chars": len(reply)})
        return self._payload(sid, reply, "gate", tr, lang, t0, False)

    # ---------------- internals
    def _apply_decision(self, gate: ToolBox, pending: dict, decision: str, lang: str, tr: Trace) -> str:
        if decision == "no":
            gate.discard_pending(pending["pending_id"])
            tr.event("tool_call", "gate", "discard_pending", {"pending_id": pending["pending_id"]})
            return g.t("declined", lang)
        t = time.perf_counter()
        res = gate.execute_pending(pending["pending_id"])
        name = {"booking": "booking_create", "cancel": "booking_cancel", "reschedule": "booking_reschedule"}.get(pending["kind"], "execute")
        if pending["kind"] == "booking" and res.get("charged_pkr"):
            tr.event("tool_call", "gate", "wallet_charge", {"amount_pkr": res["charged_pkr"], "simulated": True})
        tr.event("tool_call", "gate", name, {k: v for k, v in res.items() if k != "wallet_balance_pkr"},
                 int((time.perf_counter() - t) * 1000))
        return render_result(res, lang)

    def _route(self, text: str, lang: str, s, cust, tr: Trace) -> tuple[str, str]:
        direct_text = ""
        last_agent = s["active_agent"]
        hist = self._history(s["session_id"])[-4:]
        ctx = "Previous route: %s\nRecent messages:\n%s\nNew message: %s" % (
            last_agent or "none", "\n".join(f"{m['role']}: {m['content'][:150]}" for m in hist), text)
        try:
            res = self.llm.chat([{"role": "system", "content": ROUTER_PROMPT}, {"role": "user", "content": ctx}],
                                json_mode=True, model=config.ROUTER_MODEL, max_tokens=800)
            data = json.loads(res.content)
            route = str(data.get("route", "")).lower()
            if route not in ("home", "health", "support", "direct", "refuse"):
                raise ValueError("bad route")
            fixed = sanity_route(text, route, last_agent)
            tr.event("route", "orchestrator", fixed, {"method": "llm" if fixed == route else f"llm+rule (was {route})"},
                     res.latency_ms, res.tokens_in, res.tokens_out, res.model)
            route = fixed
            reply = str(data.get("reply", "")).strip()
            if route == "direct" and 0 < len(reply) <= 300 and "http" not in reply:
                direct_text = reply
                route = "direct_reply"
        except (LLMError, ValueError, json.JSONDecodeError) as e:
            route = sanity_route(text, keyword_route(text, last_agent), last_agent)
            tr.event("route", "orchestrator", route, {"method": "keyword_fallback", "why": type(e).__name__})
        if route in ("home", "health", "support"):
            self.store.run("UPDATE sessions SET active_agent=? WHERE session_id=?", (route, s["session_id"]))
        return route, direct_text

    def _system(self, agent: str, lang: str, cust, sid: str, handoff_note: str = "") -> str:
        box = ToolBox(self.store, self.policy, sid, agent)
        mem = {r["key"]: r["value"] for r in self.store.q("SELECT key,value FROM memory WHERE customer_id=?", (cust["customer_id"],))}
        sess = self.store.one("SELECT spend_pkr FROM sessions WHERE session_id=?", (sid,))
        recent = self.store.q(
            "SELECT b.booking_id,s.service_name,b.scheduled_for,b.slot,b.status FROM bookings b JOIN services s ON s.service_id=b.service_id "
            "WHERE b.customer_id=? AND b.session_id IS NOT NULL ORDER BY b.booked_at DESC LIMIT 3", (cust["customer_id"],))
        pend = box.get_pending()
        now = config.now()
        ctx = [f"Today: {now:%A %Y-%m-%d}, time {now:%H:%M}.",
               f"Customer: first name {cust['full_name'].split()[0]}; profile area {cust['area']}, Karachi; profile language {cust['preferred_language']}.",
               f"Saved preferences: {json.dumps(mem) if mem else 'none'}.",
               f"Session spend {money(sess['spend_pkr'])} of limit {money(config.SPEND_LIMIT_PKR)}."]
        if recent:
            ctx.append("Recent concierge bookings: " + "; ".join(f"{r['booking_id']} {r['service_name']} {r['scheduled_for']} {r['slot']} ({r['status']})" for r in recent))
        if pend:
            ctx.append(f"A {pend['kind']} proposal is awaiting the customer's confirmation: {json.dumps(pend['view'], ensure_ascii=False)[:400]}")
        if handoff_note:
            ctx.append(f"Handed off to you: {handoff_note}")
        return RULES.format(lang=lang, today=f"{now:%A %Y-%m-%d}") + "\n" + ROLE[agent] + "\n\nCONTEXT\n" + "\n".join(ctx)

    def _run_agent(self, agent: str, sid: str, text: str, lang: str, cust, s, tr: Trace, handoffs: int = 0,
                   note: str = "") -> tuple[str, str, bool]:
        tr.event("agent_start", agent, AGENT_LABEL[agent], {"handoffs": handoffs})
        box = ToolBox(self.store, self.policy, sid, agent)
        history = self._history(sid)
        messages = [{"role": "system", "content": self._system(agent, lang, cust, sid, note)}, *history,
                    {"role": "user", "content": text}]
        tools = schemas_for(agent)
        proposed, retried = False, False
        seen: set[str] = set()
        for _ in range(config.MAX_TOOL_ITERS):
            try:
                res: LLMResult = self.llm.chat(messages, tools=tools, model=config.MAIN_MODEL)
            except LLMError as e:
                if e.kind == "tool_use_failed" and not retried:
                    retried = True
                    tr.event("error", agent, "tool_use_failed_retry", {"detail": e.detail[:150]})
                    messages.append({"role": "user", "content": "(system) Your last tool call was malformed. Call the tool again with valid JSON arguments, or answer in plain text."})
                    continue
                raise
            tr.event("llm_call", agent, "chat", {"tool_calls": [c["name"] for c in res.tool_calls], "chars": len(res.content)},
                     res.latency_ms, res.tokens_in, res.tokens_out, res.model)
            if not res.tool_calls:
                return res.content, agent, proposed
            messages.append({"role": "assistant", "content": res.content or None, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                for c in res.tool_calls]})
            for c in res.tool_calls:
                sig = c["name"] + json.dumps(c["arguments"], sort_keys=True)
                t = time.perf_counter()
                if sig in seen:
                    result = {"ok": False, "error": "duplicate call; use the earlier result or answer the customer"}
                else:
                    seen.add(sig)
                    result = box.run(c["name"], c["arguments"])
                ms = int((time.perf_counter() - t) * 1000)
                tr.event("tool_call", agent, c["name"], {"args": c["arguments"], "result": self._brief(result)}, ms)
                if (c["name"] == "handoff" and result.get("ok") and agent in ("home", "health") and result.get("handoff") == "support"
                        and re.search(BOOK_INTENT, text, re.I) and not re.search(STRONG_SUPPORT, text, re.I)):
                    # paying from the wallet is part of a booking: the booking specialist keeps it
                    result = {"ok": False, "error": "Booking and wallet payment are YOUR job. Do not hand off: pick the provider and call propose_booking now."}
                if c["name"] == "handoff" and result.get("ok"):
                    if handoffs >= config.MAX_HANDOFFS:
                        result = {"ok": False, "error": "handoff limit reached; answer or escalate_to_human"}
                    else:
                        tr.event("handoff", agent, f"{agent} -> {result['handoff']}", {"reason": c["arguments"].get("reason", "")})
                        self.store.run("UPDATE sessions SET active_agent=? WHERE session_id=?", (result["handoff"], sid))
                        return self._run_agent(result["handoff"], sid, text, lang, cust, s, tr, handoffs + 1,
                                               f"{agent} specialist says: {c['arguments'].get('reason', '')}")
                if c["name"].startswith("propose_") and result.get("ok"):
                    proposed = True
                messages.append({"role": "tool", "tool_call_id": c["id"], "content": json.dumps(result, ensure_ascii=False)[:3500]})
        tr.event("error", agent, "max_iterations", {})
        return ("I couldn't finish that in one go - could you rephrase or give me the day, time and area?", agent, proposed)

    @staticmethod
    def _brief(result: dict) -> dict:
        out = {}
        for k, v in result.items():
            if isinstance(v, list) and len(v) > 3:
                out[k] = f"[{len(v)} items]"
            elif k == "view":
                out[k] = "<confirmation card>"
            else:
                out[k] = v
        return out

    def _payload(self, sid: str, reply: str, agent: str, tr: Trace, lang: str, t0: float, blocked: bool) -> dict:
        view = self.session_view(sid)
        llm_ev = [e for e in tr.events if e["kind"] == "llm_call" or (e["kind"] == "route" and e["tokens_in"])]
        tin, tout = sum(e["tokens_in"] for e in llm_ev), sum(e["tokens_out"] for e in llm_ev)
        cost = sum(config.estimate_cost_usd(e["model"], e["tokens_in"], e["tokens_out"]) for e in llm_ev)
        return {
            "reply": reply, "agent": agent, "agent_label": AGENT_LABEL.get(agent, agent), "lang": lang, "blocked": blocked,
            "turn_id": tr.turn_id, "trace": tr.events, "pending": view["pending"],
            "wallet_balance_pkr": view["wallet_balance_pkr"], "spend_pkr": view["spend_pkr"],
            "spend_limit_pkr": view["spend_limit_pkr"], "bookings": view["bookings"], "memory": view["memory"],
            "tickets": view["tickets"],
            "metrics": {"llm_calls": len(llm_ev), "tokens_in": tin, "tokens_out": tout,
                        "latency_ms": int((time.perf_counter() - t0) * 1000), "est_cost_usd": round(cost, 6)},
        }
