"""Domain tools exposed to the agents + the confirmation-gated executor.

Design rule: LLM-callable tools can only *read* or *propose*. Anything that changes money or bookings
(book / cancel / reschedule + wallet charge) is performed by `ToolBox.execute_pending`, which is only
reachable from the server-side confirmation gate (explicit user "yes" or the Confirm button).
"""
from __future__ import annotations

import difflib
import json
import re
import uuid
from datetime import date, datetime, timedelta

from . import config
from .pii import redact
from .policy import PolicyIndex
from .store import Store

AGENT_SCOPE: dict[str, set[str] | None] = {
    "home": {"Home Services", "Education", "Bills & Top-ups"},
    "health": {"Health"},
    "support": None,  # read-only on any category
}

AREA_ALIASES = {
    "defence": "DHA", "dha": "DHA", "fb": "FB Area", "federal b area": "FB Area", "f.b. area": "FB Area",
    "gulshan": "Gulshan-e-Iqbal", "johar": "Gulistan-e-Johar", "gulistan": "Gulistan-e-Johar",
    "gulistan e johar": "Gulistan-e-Johar", "gulshan e iqbal": "Gulshan-e-Iqbal", "n nazimabad": "North Nazimabad",
    "north nazim": "North Nazimabad",
}

SERVICE_SYNONYMS = {
    "ac": "S001", "a/c": "S001", "air conditioner": "S001", "air conditioning": "S001", "ac repair": "S001",
    "electrician": "S002", "bijli wala": "S002", "wiring": "S002", "switch": "S002",
    "plumber": "S003", "nalka": "S003", "pipe": "S003", "leakage": "S003", "leak": "S003",
    "deep cleaning": "S004", "cleaning": "S004", "clean": "S004", "safai": "S004",
    "carpenter": "S005", "furniture": "S005", "darwaza": "S005",
    "pest control": "S006", "pest": "S006", "keera": "S006", "cockroach": "S006", "termite": "S006",
    "gp": "S007", "doctor": "S007", "consultation": "S007", "physician": "S007",
    "lab test": "S008", "lab": "S008", "blood test": "S008",
    "physio": "S009", "physiotherapy": "S009", "physiotherapist": "S009",
    "dentist": "S010", "dental": "S010", "teeth": "S010", "daant": "S010",
    "electricity bill": "S011", "bijli bill": "S011", "k-electric": "S011", "ke bill": "S011",
    "mobile top-up": "S012", "top-up": "S012", "topup": "S012", "recharge": "S012", "load": "S012",
    "internet bill": "S013", "wifi": "S013", "internet": "S013",
    "gas bill": "S014", "gas": "S014", "sui gas": "S014",
    "math": "S015", "maths": "S015", "home tutor": "S015",
    "quran": "S016", "qari": "S016", "quran tutor": "S016",
    "coding": "S017", "programming": "S017", "coding class": "S017",
}

MEMORY_KEYS = {"area", "preferred_time", "provider_gender_preference", "payment_method", "language", "household_note"}
SLOTS = ["09:00", "11:00", "13:00", "15:00", "17:00", "19:00"]
PAY_METHODS = {"wallet": "wallet", "sahulat wallet": "wallet", "cash": "cash", "cash on service": "cash"}


def money(n: int | float) -> str:
    return f"PKR {int(n):,}"


def _fn(name: str, desc: str, props: dict, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required or []}}}


S = lambda d: {"type": "string", "description": d}  # noqa: E731
B = lambda d: {"type": "boolean", "description": d}  # noqa: E731

TOOL_SPECS = {
    "search_providers": _fn(
        "search_providers",
        "Find providers for a service in the customer's area. Returns top matches with ratings, verified flag, "
        "estimated price range and next open slots.",
        {"service": S("Service name, e.g. 'AC Repair', 'plumber', 'GP Consultation', 'Quran tutor'"),
         "area": S("Karachi area, e.g. 'DHA', 'Gulshan-e-Iqbal'. Use the customer's area if not stated."),
         "verified_only": B("Only providers with passed ID checks")},
        ["service"]),
    "check_availability": _fn(
        "check_availability", "List open slots for one provider (optionally one date, YYYY-MM-DD).",
        {"provider_id": S("e.g. P0025"), "date": S("YYYY-MM-DD, optional")}, ["provider_id"]),
    "propose_booking": _fn(
        "propose_booking",
        "Prepare a booking for the customer to confirm. Does NOT book or charge anything: the customer must "
        "confirm afterwards. Call only once provider, date, slot and area are known.",
        {"provider_id": S("e.g. P0025"), "date": S("YYYY-MM-DD"), "slot": S("HH:MM, one of 09:00 11:00 13:00 15:00 17:00 19:00"),
         "area": S("Service address area"), "payment_method": S("'wallet' (default) or 'cash'"),
         "notes": S("Short note for the provider, e.g. 'female provider if possible'")},
        ["provider_id", "date", "slot", "area"]),
    "list_my_bookings": _fn(
        "list_my_bookings", "The customer's most recent bookings (history).",
        {"limit": {"type": "integer", "description": "1-8, default 5"}}),
    "lookup_booking": _fn(
        "lookup_booking", "Details of one booking owned by this customer.", {"booking_id": S("e.g. B003156")}, ["booking_id"]),
    "lookup_payment": _fn(
        "lookup_payment", "Payment record for one of the customer's bookings.", {"booking_id": S("e.g. B003156")}, ["booking_id"]),
    "check_refund_eligibility": _fn(
        "check_refund_eligibility", "Apply the refund policy to one of the customer's bookings (read-only).",
        {"booking_id": S("e.g. B003156")}, ["booking_id"]),
    "propose_cancellation": _fn(
        "propose_cancellation", "Prepare a cancellation (with any late fee) for the customer to confirm. Does not cancel by itself.",
        {"booking_id": S("e.g. B008074")}, ["booking_id"]),
    "propose_reschedule": _fn(
        "propose_reschedule", "Prepare moving a booking to another open slot of the same provider. Customer must confirm.",
        {"booking_id": S("e.g. B008074"), "new_date": S("YYYY-MM-DD"), "new_slot": S("HH:MM")},
        ["booking_id", "new_date", "new_slot"]),
    "get_wallet": _fn("get_wallet", "Simulated Sahulat Wallet balance and this session's spend vs limit.", {}),
    "retrieve_policy": _fn(
        "retrieve_policy",
        "Search the Sahulat Help Centre (refunds, cancellations, pricing, payments, safety, support hours). "
        "Write the query in English. Answers MUST be grounded in the returned text.",
        {"query": S("English search query")}, ["query"]),
    "escalate_to_human": _fn(
        "escalate_to_human", "Create a ticket for human support (complaints, disputes, safety, anything you cannot resolve).",
        {"reason": S("One or two sentences, no personal data"), "urgency": S("'normal' or 'urgent' (safety issues)"),
         "booking_id": S("Related booking, optional")}, ["reason"]),
    "remember": _fn(
        "remember", "Save a durable customer preference for future turns/sessions.",
        {"key": S("one of: area, preferred_time, provider_gender_preference, payment_method, language, household_note"),
         "value": S("short value")}, ["key", "value"]),
    "handoff": _fn(
        "handoff", "Pass the conversation to another specialist when the request is outside your scope.",
        {"to": S("'home', 'health' or 'support'"), "reason": S("why")}, ["to", "reason"]),
}

AGENT_TOOLS = {
    "home": ["search_providers", "check_availability", "propose_booking", "list_my_bookings", "retrieve_policy",
             "remember", "get_wallet", "escalate_to_human", "handoff"],
    "health": ["search_providers", "check_availability", "propose_booking", "list_my_bookings", "retrieve_policy",
               "remember", "get_wallet", "escalate_to_human", "handoff"],
    "support": ["retrieve_policy", "lookup_booking", "lookup_payment", "check_refund_eligibility", "propose_cancellation",
                "propose_reschedule", "list_my_bookings", "get_wallet", "escalate_to_human", "remember", "handoff"],
}


def schemas_for(agent: str) -> list[dict]:
    return [TOOL_SPECS[n] for n in AGENT_TOOLS[agent]]


def slot_dt(d: str, slot: str | None) -> datetime:
    return datetime.fromisoformat(f"{d} {slot or '09:00'}")


class ToolBox:
    def __init__(self, store: Store, policy: PolicyIndex, session_id: str, agent: str = "gate"):
        self.store, self.policy, self.session_id, self.agent = store, policy, session_id, agent
        sess = store.one("SELECT * FROM sessions WHERE session_id=?", (session_id,))
        if not sess:
            raise KeyError("unknown session")
        self.customer_id = sess["customer_id"]
        self.customer = store.one("SELECT * FROM customers WHERE customer_id=?", (self.customer_id,))

    # ---------------------------------------------------------------- dispatch
    def run(self, name: str, args: dict) -> dict:
        if name not in AGENT_TOOLS.get(self.agent, []):
            return {"ok": False, "error": f"tool '{name}' is not available to the {self.agent} agent"}
        fn = getattr(self, f"t_{name}", None)
        if fn is None:
            return {"ok": False, "error": f"unknown tool {name}"}
        try:
            return fn(**{k: v for k, v in (args or {}).items() if not k.startswith("_")})
        except TypeError as e:
            return {"ok": False, "error": f"bad arguments: {e}"}
        except Exception as e:  # tool bugs must never crash the chat turn
            return {"ok": False, "error": f"tool failure: {type(e).__name__}"}

    # ---------------------------------------------------------------- helpers
    def _areas(self) -> list[str]:
        return [r["area"] for r in self.store.q("SELECT DISTINCT area FROM customers ORDER BY area")]

    def normalize_area(self, text: str | None) -> tuple[str | None, str | None]:
        if not text:
            return None, None
        t = re.sub(r"\s+", " ", text.strip().lower())
        areas = self._areas()
        for a in areas:
            if a.lower() == t:
                return a, None
        if t in AREA_ALIASES:
            return AREA_ALIASES[t], None
        hits = [a for a in areas if t in a.lower() or a.lower() in t]
        if len(hits) == 1:
            return hits[0], None
        if len(hits) > 1:
            return None, f"'{text}' is ambiguous: {', '.join(hits)}"
        close = difflib.get_close_matches(text, areas, n=1, cutoff=0.7)
        if close:
            return close[0], None
        return None, f"unknown area '{text}'. Supported areas: {', '.join(areas)}"

    def resolve_services(self, query: str) -> list:
        q = (query or "").strip().lower()
        if not q:
            return []
        svcs = self.store.q("SELECT * FROM services")
        by_id = {s["service_id"].lower(): s for s in svcs}
        if q in by_id:
            return [by_id[q]]
        for s in svcs:
            if s["service_name"].lower() == q:
                return [s]
        for key in sorted(SERVICE_SYNONYMS, key=len, reverse=True):
            if re.search(rf"(?<![a-z]){re.escape(key)}(?![a-z])", q):
                return [by_id[SERVICE_SYNONYMS[key].lower()]]
        hits = [s for s in svcs if q in s["service_name"].lower() or s["service_name"].lower() in q]
        if hits:
            return hits
        names = {s["service_name"].lower(): s for s in svcs}
        close = difflib.get_close_matches(q, list(names), n=2, cutoff=0.6)
        return [names[c] for c in close]

    def _in_scope(self, category: str) -> bool:
        scope = AGENT_SCOPE.get(self.agent)
        return scope is None or category in scope

    def _session(self):
        return self.store.one("SELECT * FROM sessions WHERE session_id=?", (self.session_id,))

    def wallet_balance(self) -> int:
        self.store.run("INSERT OR IGNORE INTO wallets VALUES(?,?)", (self.customer_id, config.WALLET_START_PKR))
        return self.store.one("SELECT balance_pkr FROM wallets WHERE customer_id=?", (self.customer_id,))["balance_pkr"]

    def _open_slots(self, provider_ids: list[str], on_date: str | None = None) -> dict[str, list[str]]:
        if not provider_ids:
            return {}
        marks = ",".join("?" * len(provider_ids))
        sql = f"SELECT provider_id,date,slot FROM availability WHERE provider_id IN ({marks}) AND taken=0"
        args: list = list(provider_ids)
        if on_date:
            sql += " AND date=?"
            args.append(on_date)
        sql += " ORDER BY date,slot"
        now = config.now()
        out: dict[str, list[str]] = {p: [] for p in provider_ids}
        for r in self.store.q(sql, tuple(args)):
            if slot_dt(r["date"], r["slot"]) > now:
                out[r["provider_id"]].append(f"{r['date']} {r['slot']}")
        return out

    def _own_booking(self, booking_id: str):
        bid = (booking_id or "").strip().upper()
        if not re.fullmatch(r"B\d{6}", bid):
            return None
        b = self.store.one(
            "SELECT b.*, s.service_name, s.category, p.provider_name FROM bookings b "
            "JOIN services s ON s.service_id=b.service_id LEFT JOIN providers p ON p.provider_id=b.provider_id "
            "WHERE b.booking_id=? AND b.customer_id=?", (bid, self.customer_id))
        return b

    def _create_pending(self, kind: str, payload: dict, view: dict, amount: int) -> dict:
        self.store.run("UPDATE pending_actions SET status='superseded' WHERE session_id=? AND status='pending'",
                       (self.session_id,))
        pid = "PA" + uuid.uuid4().hex[:8].upper()
        self.store.run(
            "INSERT INTO pending_actions VALUES(?,?,?,?,?,?,?,?)",
            (pid, self.session_id, kind, json.dumps(payload), json.dumps(view, ensure_ascii=False), amount,
             "pending", config.now().isoformat(timespec="seconds")))
        return {"pending_id": pid, "view": view}

    # ---------------------------------------------------------------- read tools
    def t_search_providers(self, service: str, area: str | None = None, verified_only: bool = False) -> dict:
        svcs = self.resolve_services(service)
        if not svcs:
            names = [s["service_name"] for s in self.store.q("SELECT * FROM services") if self._in_scope(s["category"])]
            return {"ok": False, "error": "unknown_service", "available_services": names}
        scoped = [s for s in svcs if self._in_scope(s["category"])]
        if not scoped:
            return {"ok": False, "error": "out_of_scope",
                    "hint": f"'{svcs[0]['service_name']}' is a {svcs[0]['category']} service; call handoff to the right specialist"}
        a = None
        if area or self.customer["area"]:
            a, err = self.normalize_area(area or self.customer["area"])
            if err:
                return {"ok": False, "error": err}
        ids = ",".join("?" * len(scoped))
        provs = self.store.q(f"SELECT * FROM providers WHERE service_id IN ({ids})", tuple(s["service_id"] for s in scoped))
        smap = {s["service_id"]: s for s in scoped}
        if a:
            provs = [p for p in provs if a in p["areas_served"].split(";")]
        if verified_only:
            provs = [p for p in provs if p["verified"]]
        slots = self._open_slots([p["provider_id"] for p in provs])
        provs = [p for p in provs if slots[p["provider_id"]]]
        provs.sort(key=lambda p: (-p["verified"], -p["rating_avg"], -p["years_experience"]))
        top = provs[:5]
        if not top:
            return {"ok": True, "count": 0, "area": a,
                    "note": "No provider with open slots serves this area for that service. Try a nearby area or another day."}
        return {"ok": True, "count": len(provs), "area": a, "providers": [{
            "provider_id": p["provider_id"], "name": p["provider_name"], "service": smap[p["service_id"]]["service_name"],
            "rating": p["rating_avg"], "years_experience": p["years_experience"], "verified": bool(p["verified"]),
            "est_price_range_pkr": [smap[p["service_id"]]["min_price_pkr"], smap[p["service_id"]]["max_price_pkr"]],
            "next_open_slots": slots[p["provider_id"]][:3]} for p in top],
            "note": "Prices are ranges; the provider confirms the final quote before starting."}

    def t_check_availability(self, provider_id: str, date: str | None = None) -> dict:
        p = self.store.one("SELECT * FROM providers WHERE provider_id=?", ((provider_id or "").upper(),))
        if not p:
            return {"ok": False, "error": "provider not found"}
        if date:
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except ValueError:
                return {"ok": False, "error": "date must be YYYY-MM-DD"}
        slots = self._open_slots([p["provider_id"]], date)[p["provider_id"]]
        res = {"ok": True, "provider_id": p["provider_id"], "name": p["provider_name"], "open_slots": slots[:12]}
        if not slots:
            res["note"] = "No open slots" + (f" on {date}" if date else "") + \
                ". Availability data covers 2026-12-06 to 2026-12-12 only."
        return res

    def t_list_my_bookings(self, limit: int = 5) -> dict:
        limit = max(1, min(int(limit or 5), 8))
        rows = self.store.q(
            "SELECT b.booking_id,b.scheduled_for,b.slot,b.status,b.quoted_price_pkr,b.payment_method,b.channel,"
            "s.service_name FROM bookings b JOIN services s ON s.service_id=b.service_id WHERE b.customer_id=? "
            "ORDER BY (b.session_id IS NOT NULL) DESC, b.scheduled_for DESC, b.booking_id DESC LIMIT ?",
            (self.customer_id, limit))
        return {"ok": True, "bookings": [dict(r) for r in rows]}

    def t_lookup_booking(self, booking_id: str) -> dict:
        b = self._own_booking(booking_id)
        if not b:  # same answer for "doesn't exist" and "not yours" -> no enumeration of other customers' bookings
            return {"ok": False, "error": "No booking with that ID was found on this account."}
        return {"ok": True, "booking_id": b["booking_id"], "service": b["service_name"], "category": b["category"],
                "provider": b["provider_name"], "area": b["area"], "date": b["scheduled_for"], "slot": b["slot"],
                "status": b["status"], "quoted_price_pkr": b["quoted_price_pkr"], "payment_method": b["payment_method"]}

    def t_lookup_payment(self, booking_id: str) -> dict:
        b = self._own_booking(booking_id)
        if not b:
            return {"ok": False, "error": "No booking with that ID was found on this account."}
        pay = self.store.one("SELECT method,amount_pkr,paid_at FROM payments WHERE booking_id=?", (b["booking_id"],))
        if pay:
            return {"ok": True, "booking_id": b["booking_id"], "payment_recorded": True, "method": pay["method"],
                    "amount_pkr": pay["amount_pkr"], "paid_at": pay["paid_at"]}
        if b["payment_method"]:
            return {"ok": True, "booking_id": b["booking_id"], "payment_recorded": True, "method": b["payment_method"],
                    "amount_pkr": b["quoted_price_pkr"] if b["payment_method"] == "wallet" else 0,
                    "note": "cash on service: nothing charged online" if b["payment_method"] == "cash" else None}
        return {"ok": True, "booking_id": b["booking_id"], "payment_recorded": False,
                "note": "No payment is recorded for this booking. If money was deducted, it is auto-reversed within 24 hours; otherwise escalate."}

    def t_check_refund_eligibility(self, booking_id: str) -> dict:
        b = self._own_booking(booking_id)
        if not b:
            return {"ok": False, "error": "No booking with that ID was found on this account."}
        pay = self.store.one("SELECT method FROM payments WHERE booking_id=?", (b["booking_id"],))
        method = (pay["method"] if pay else None) or {"wallet": "Sahulat Wallet", "cash": "Cash On Service"}.get(b["payment_method"] or "", None)
        if method == "Card":
            timeline = "7 days to the original card"
        elif method in (None, "Cash On Service"):
            timeline = "no online payment on record (cash on service) - nothing to return to a card/wallet"
        else:
            timeline = "3-5 working days to the original payment method"
        days = (config.now().date() - date.fromisoformat(b["scheduled_for"])).days
        st = b["status"]
        r = {"ok": True, "booking_id": b["booking_id"], "status": st, "service": b["service_name"],
             "quoted_price_pkr": b["quoted_price_pkr"], "refund_timeline": timeline}
        if st == "No-show":
            r.update(eligible=True, refund_type="full", max_refund_pkr=b["quoted_price_pkr"],
                     reason="Provider did not arrive within 60 minutes of the slot.", policy_section="Refunds")
        elif st == "In Progress":
            r.update(eligible=True, refund_type="partial", max_refund_pkr=b["quoted_price_pkr"] // 2,
                     reason="If work is left incomplete a partial refund (up to 50%) is possible after support review within 48 hours.",
                     policy_section="Refunds")
        elif st == "Cancelled":
            r.update(eligible=True, refund_type="refund_of_amount_paid", max_refund_pkr=b["quoted_price_pkr"],
                     reason="Booking was cancelled; any amount paid goes back to the original payment method (less a late fee if one applied).",
                     policy_section="Refunds / Cancellations")
        elif st == "Completed":
            # Data-pack ground truth (bookings_lookup.xlsx) marks completed bookings as not refundable; within 7 days a
            # complaint about the work can still be raised for human review.
            r.update(eligible=False, refund_type="none", max_refund_pkr=0, policy_section="Refunds",
                     reason=("Completed bookings are not automatically refundable. Within 7 days of the visit you can raise a complaint "
                             "(e.g. incomplete work) for support review." if days <= 7 else
                             "Completed and rated bookings are not refundable after 7 days."),
                     can_raise_complaint=days <= 7)
        else:  # Pending
            r.update(eligible=False, refund_type="none", max_refund_pkr=0,
                     reason="The service has not been delivered yet - cancel instead (free up to 2 hours before the slot).",
                     policy_section="Cancellations & rescheduling")
        r["next_step"] = ("Offer to escalate_to_human so support can process/review the refund." if r["eligible"]
                          else "Explain why; offer escalate_to_human if the customer disputes it.")
        return r

    def t_get_wallet(self) -> dict:
        s = self._session()
        return {"ok": True, "wallet_balance_pkr": self.wallet_balance(), "session_spend_pkr": s["spend_pkr"],
                "session_limit_pkr": config.SPEND_LIMIT_PKR,
                "session_remaining_pkr": max(0, config.SPEND_LIMIT_PKR - s["spend_pkr"]),
                "note": "Simulated wallet for the demo."}

    def t_retrieve_policy(self, query: str) -> dict:
        hits = self.policy.search(query)
        if not hits:
            return {"ok": True, "found": False, "note": "No matching policy text. Do not guess; offer human support."}
        return {"ok": True, "found": True, "passages": hits}

    def t_escalate_to_human(self, reason: str, urgency: str = "normal", booking_id: str | None = None) -> dict:
        urgency = "urgent" if str(urgency).lower() == "urgent" else "normal"
        bid = None
        if booking_id:
            b = self._own_booking(booking_id)
            bid = b["booking_id"] if b else None
        tid = self.store.run(
            "INSERT INTO tickets(customer_id,session_id,booking_id,reason,urgency,status,created_at) VALUES(?,?,?,?,?,?,?)",
            (self.customer_id, self.session_id, bid, redact(str(reason))[:400], urgency, "open",
             config.now().isoformat(timespec="seconds")))
        return {"ok": True, "ticket_id": f"T{tid:05d}", "urgency": urgency,
                "sla": "Handled immediately" if urgency == "urgent" else "Human support is available 9am-9pm; AI assistant 24/7."}

    def t_remember(self, key: str, value: str) -> dict:
        key = (key or "").strip().lower()
        if key not in MEMORY_KEYS:
            return {"ok": False, "error": f"key must be one of {sorted(MEMORY_KEYS)}"}
        value = redact(str(value).strip())[:80]
        if key == "area":
            a, err = self.normalize_area(value)
            if err:
                return {"ok": False, "error": err}
            value = a
        self.store.run("INSERT INTO memory VALUES(?,?,?,?) ON CONFLICT(customer_id,key) DO UPDATE SET "
                       "value=excluded.value, updated_at=excluded.updated_at",
                       (self.customer_id, key, value, config.now().isoformat(timespec="seconds")))
        return {"ok": True, "saved": {key: value}}

    def t_handoff(self, to: str, reason: str) -> dict:
        to = (to or "").lower()
        if to not in AGENT_TOOLS or to == self.agent:
            return {"ok": False, "error": "invalid handoff target"}
        return {"ok": True, "handoff": to, "reason": reason}

    # ---------------------------------------------------------------- propose tools (no side effects except a pending row)
    def _check_spend(self, amount: int) -> str | None:
        s = self._session()
        if s["spend_pkr"] + amount > config.SPEND_LIMIT_PKR:
            return (f"Session spend limit is {money(config.SPEND_LIMIT_PKR)}; already {money(s['spend_pkr'])} used, "
                    f"so {money(amount)} would exceed it.")
        return None

    def t_propose_booking(self, provider_id: str, date: str, slot: str, area: str,
                          payment_method: str = "wallet", notes: str = "") -> dict:
        p = self.store.one("SELECT p.*, s.service_name, s.min_price_pkr, s.max_price_pkr FROM providers p "
                           "JOIN services s ON s.service_id=p.service_id WHERE p.provider_id=?", ((provider_id or "").upper(),))
        if not p:
            return {"ok": False, "error": "provider not found"}
        if not self._in_scope(p["category"]):
            return {"ok": False, "error": "out_of_scope", "hint": f"{p['category']} is handled by another specialist; call handoff"}
        try:
            datetime.strptime(date, "%Y-%m-%d")
        except (ValueError, TypeError):
            return {"ok": False, "error": "date must be YYYY-MM-DD"}
        if slot not in SLOTS:
            return {"ok": False, "error": f"slot must be one of {SLOTS}"}
        if slot_dt(date, slot) <= config.now():
            return {"ok": False, "error": "that slot is in the past"}
        av = self.store.one("SELECT taken FROM availability WHERE provider_id=? AND date=? AND slot=?",
                            (p["provider_id"], date, slot))
        if not av or av["taken"]:
            nxt = self._open_slots([p["provider_id"]])[p["provider_id"]][:4]
            return {"ok": False, "error": "slot not available", "alternatives": nxt}
        a, err = self.normalize_area(area)
        if err:
            return {"ok": False, "error": err}
        if a not in p["areas_served"].split(";"):
            return {"ok": False, "error": f"{p['provider_name']} does not serve {a}", "serves": p["areas_served"].split(";")}
        method = PAY_METHODS.get((payment_method or "wallet").strip().lower())
        if not method:
            return {"ok": False, "error": "In this demo only 'wallet' (simulated) or 'cash' on service can be used"}
        clash = self.store.one(
            "SELECT booking_id FROM bookings WHERE customer_id=? AND scheduled_for=? AND slot=? "
            "AND status NOT IN ('Cancelled','No-show','Completed')", (self.customer_id, date, slot))
        if clash:
            return {"ok": False, "error": f"You already have booking {clash['booking_id']} at that time"}
        price = int(round((p["min_price_pkr"] + p["max_price_pkr"]) / 2 / 50.0) * 50)
        spend_err = self._check_spend(price)
        if spend_err:
            return {"ok": False, "error": "spend_limit", "detail": spend_err}
        if method == "wallet" and self.wallet_balance() < price:
            return {"ok": False, "error": f"Wallet balance {money(self.wallet_balance())} is below {money(price)}; use cash on service"}
        view = {"kind": "booking", "title": f"Book {p['service_name']}", "rows": [
            ["Provider", f"{p['provider_name']} ({p['provider_id']})" + (" ✓ verified" if p["verified"] else "")],
            ["Rating", f"{p['rating_avg']} ★ · {p['years_experience']} yrs"],
            ["When", f"{date} at {slot}"], ["Area", a],
            ["Estimated quote", money(price)], ["Payment", "Sahulat Wallet (charged on confirm)" if method == "wallet" else "Cash on service"]],
            "amount_pkr": price, "note": "The provider confirms the final quote before starting."}
        payload = {"provider_id": p["provider_id"], "service_id": p["service_id"], "date": date, "slot": slot,
                   "area": a, "price": price, "payment_method": method, "notes": redact(notes or "")[:120]}
        pend = self._create_pending("booking", payload, view, price)
        return {"ok": True, "status": "awaiting_customer_confirmation", **pend,
                "instruction": "Summarise this and ask the customer to confirm (yes/no). NOTHING is booked or charged yet."}

    def _fee_for(self, b, when: datetime) -> tuple[int, float]:
        hours = (when - config.now()).total_seconds() / 3600
        fee = config.LATE_FEE_HOME_PKR if (hours < 2 and b["category"] == "Home Services") else 0
        return fee, hours

    def t_propose_cancellation(self, booking_id: str) -> dict:
        b = self._own_booking(booking_id)
        if not b:
            return {"ok": False, "error": "No booking with that ID was found on this account."}
        if b["status"] != "Pending":
            return {"ok": False, "error": f"Only Pending bookings can be cancelled; this one is {b['status']}. "
                                           "For refunds use check_refund_eligibility."}
        when = slot_dt(b["scheduled_for"], b["slot"])
        if when <= config.now():
            return {"ok": False, "error": "The slot time has already passed; see refund policy or escalate."}
        fee, hours = self._fee_for(b, when)
        paid = b["quoted_price_pkr"] if b["payment_method"] == "wallet" else 0
        view = {"kind": "cancel", "title": f"Cancel {b['service_name']}", "rows": [
            ["Booking", b["booking_id"]], ["When", f"{b['scheduled_for']} at {b['slot'] or '09:00'}"],
            ["Late fee", money(fee) if fee else "None (free cancellation)"],
            ["Refund to wallet", money(max(0, paid - fee)) if paid else "—"]], "amount_pkr": 0, "fee_pkr": fee,
            "note": f"{hours:.1f} hours before the slot."}
        pend = self._create_pending("cancel", {"booking_id": b["booking_id"], "fee": fee}, view, 0)
        return {"ok": True, "status": "awaiting_customer_confirmation", "late_fee_pkr": fee, **pend,
                "instruction": "Explain the fee rule and ask the customer to confirm. NOTHING is cancelled yet."}

    def t_propose_reschedule(self, booking_id: str, new_date: str, new_slot: str) -> dict:
        b = self._own_booking(booking_id)
        if not b:
            return {"ok": False, "error": "No booking with that ID was found on this account."}
        if b["status"] != "Pending":
            return {"ok": False, "error": f"Only Pending bookings can be rescheduled; this one is {b['status']}."}
        old = slot_dt(b["scheduled_for"], b["slot"])
        if (old - config.now()).total_seconds() < 2 * 3600:
            return {"ok": False, "error": "Rescheduling is free only up to 2 hours before the slot; this is too late. "
                                           "Offer cancellation (fee may apply) or human support."}
        if new_slot not in SLOTS or slot_dt(new_date, new_slot) <= config.now():
            return {"ok": False, "error": "new slot invalid or in the past"}
        av = self.store.one("SELECT taken FROM availability WHERE provider_id=? AND date=? AND slot=?",
                            (b["provider_id"], new_date, new_slot))
        if not av or av["taken"]:
            return {"ok": False, "error": "new slot not available",
                    "alternatives": self._open_slots([b["provider_id"]])[b["provider_id"]][:4]}
        view = {"kind": "reschedule", "title": f"Reschedule {b['service_name']}", "rows": [
            ["Booking", b["booking_id"]], ["From", f"{b['scheduled_for']} {b['slot'] or '09:00'}"],
            ["To", f"{new_date} {new_slot}"], ["Fee", "None"]], "amount_pkr": 0}
        pend = self._create_pending("reschedule", {"booking_id": b["booking_id"], "date": new_date, "slot": new_slot}, view, 0)
        return {"ok": True, "status": "awaiting_customer_confirmation", **pend,
                "instruction": "Ask the customer to confirm. NOTHING is changed yet."}

    # ---------------------------------------------------------------- confirmation-gated executor
    def get_pending(self) -> dict | None:
        r = self.store.one("SELECT * FROM pending_actions WHERE session_id=? AND status='pending' ORDER BY created_at DESC LIMIT 1",
                           (self.session_id,))
        if not r:
            return None
        age = (config.now() - datetime.fromisoformat(r["created_at"])).total_seconds() / 60
        if age > config.PENDING_TTL_MIN and config.now().date() == datetime.fromisoformat(r["created_at"]).date():
            self.store.run("UPDATE pending_actions SET status='expired' WHERE pending_id=?", (r["pending_id"],))
            return None
        return {"pending_id": r["pending_id"], "kind": r["kind"], "view": json.loads(r["summary"]),
                "amount_pkr": r["amount_pkr"]}

    def discard_pending(self, pending_id: str) -> bool:
        self.store.run("UPDATE pending_actions SET status='declined' WHERE pending_id=? AND session_id=? AND status='pending'",
                       (pending_id, self.session_id))
        return True

    def execute_pending(self, pending_id: str) -> dict:
        """Perform the confirmed action atomically. Re-validates everything (state may have changed)."""
        ts = config.now().isoformat(timespec="seconds")
        with self.store.tx() as c:
            p = c.execute("SELECT * FROM pending_actions WHERE pending_id=? AND session_id=?",
                          (pending_id, self.session_id)).fetchone()
            if not p or p["status"] != "pending":
                return {"ok": False, "error": "no_pending", "detail": "Nothing is waiting for confirmation (already handled or expired)."}
            data = json.loads(p["payload"])
            sess = c.execute("SELECT * FROM sessions WHERE session_id=?", (self.session_id,)).fetchone()
            c.execute("INSERT OR IGNORE INTO wallets VALUES(?,?)", (self.customer_id, config.WALLET_START_PKR))
            bal = c.execute("SELECT balance_pkr FROM wallets WHERE customer_id=?", (self.customer_id,)).fetchone()[0]

            if p["kind"] == "booking":
                av = c.execute("SELECT taken FROM availability WHERE provider_id=? AND date=? AND slot=?",
                               (data["provider_id"], data["date"], data["slot"])).fetchone()
                if not av or av["taken"]:
                    c.execute("UPDATE pending_actions SET status='failed' WHERE pending_id=?", (pending_id,))
                    return {"ok": False, "error": "slot_taken", "detail": "That slot was just taken by someone else."}
                price = data["price"]
                if sess["spend_pkr"] + price > config.SPEND_LIMIT_PKR:
                    c.execute("UPDATE pending_actions SET status='failed' WHERE pending_id=?", (pending_id,))
                    return {"ok": False, "error": "spend_limit",
                            "detail": f"Session spend limit of {money(config.SPEND_LIMIT_PKR)} would be exceeded."}
                if data["payment_method"] == "wallet" and bal < price:
                    c.execute("UPDATE pending_actions SET status='failed' WHERE pending_id=?", (pending_id,))
                    return {"ok": False, "error": "insufficient_wallet", "detail": "Wallet balance is too low."}
                last = c.execute("SELECT MAX(booking_id) FROM bookings").fetchone()[0]
                bid = f"B{int(last[1:]) + 1:06d}"
                c.execute("INSERT INTO bookings(booking_id,customer_id,provider_id,service_id,area,booked_at,scheduled_for,slot,"
                          "status,quoted_price_pkr,channel,payment_method,session_id,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                          (bid, self.customer_id, data["provider_id"], data["service_id"], data["area"], ts, data["date"],
                           data["slot"], "Pending", price, "AI Assistant", data["payment_method"], self.session_id, data["notes"]))
                c.execute("UPDATE availability SET taken=1 WHERE provider_id=? AND date=? AND slot=?",
                          (data["provider_id"], data["date"], data["slot"]))
                charged = 0
                if data["payment_method"] == "wallet":
                    c.execute("UPDATE wallets SET balance_pkr=balance_pkr-? WHERE customer_id=?", (price, self.customer_id))
                    c.execute("INSERT INTO wallet_tx(customer_id,session_id,booking_id,amount_pkr,kind,ts) VALUES(?,?,?,?,?,?)",
                              (self.customer_id, self.session_id, bid, -price, "charge", ts))
                    charged = price
                c.execute("UPDATE sessions SET spend_pkr=spend_pkr+? WHERE session_id=?", (price, self.session_id))
                c.execute("UPDATE pending_actions SET status='executed' WHERE pending_id=?", (pending_id,))
                prov = c.execute("SELECT provider_name FROM providers WHERE provider_id=?", (data["provider_id"],)).fetchone()[0]
                svc = c.execute("SELECT service_name FROM services WHERE service_id=?", (data["service_id"],)).fetchone()[0]
                return {"ok": True, "kind": "booking", "booking_id": bid, "service": svc, "provider": prov,
                        "date": data["date"], "slot": data["slot"], "price_pkr": price, "charged_pkr": charged,
                        "payment_method": data["payment_method"], "wallet_balance_pkr": bal - charged,
                        "session_spend_pkr": sess["spend_pkr"] + price}

            if p["kind"] == "cancel":
                b = c.execute("SELECT * FROM bookings WHERE booking_id=? AND customer_id=?",
                              (data["booking_id"], self.customer_id)).fetchone()
                if not b or b["status"] != "Pending":
                    c.execute("UPDATE pending_actions SET status='failed' WHERE pending_id=?", (pending_id,))
                    return {"ok": False, "error": "not_cancellable", "detail": "That booking can no longer be cancelled."}
                fee = data["fee"]
                c.execute("UPDATE bookings SET status='Cancelled' WHERE booking_id=?", (b["booking_id"],))
                c.execute("UPDATE availability SET taken=0 WHERE provider_id=? AND date=? AND slot=?",
                          (b["provider_id"], b["scheduled_for"], b["slot"]))
                refund = 0
                if b["payment_method"] == "wallet":
                    refund = max(0, b["quoted_price_pkr"] - fee)
                    c.execute("UPDATE wallets SET balance_pkr=balance_pkr+? WHERE customer_id=?", (refund, self.customer_id))
                    c.execute("INSERT INTO wallet_tx(customer_id,session_id,booking_id,amount_pkr,kind,ts) VALUES(?,?,?,?,?,?)",
                              (self.customer_id, self.session_id, b["booking_id"], refund, "refund", ts))
                c.execute("UPDATE pending_actions SET status='executed' WHERE pending_id=?", (pending_id,))
                return {"ok": True, "kind": "cancel", "booking_id": b["booking_id"], "fee_pkr": fee,
                        "refunded_pkr": refund, "wallet_balance_pkr": bal + refund,
                        "fee_due_pkr": fee if (fee and b["payment_method"] != "wallet") else 0}

            if p["kind"] == "reschedule":
                b = c.execute("SELECT * FROM bookings WHERE booking_id=? AND customer_id=?",
                              (data["booking_id"], self.customer_id)).fetchone()
                av = c.execute("SELECT taken FROM availability WHERE provider_id=? AND date=? AND slot=?",
                               (b["provider_id"] if b else "", data["date"], data["slot"])).fetchone()
                if not b or b["status"] != "Pending" or not av or av["taken"]:
                    c.execute("UPDATE pending_actions SET status='failed' WHERE pending_id=?", (pending_id,))
                    return {"ok": False, "error": "not_reschedulable", "detail": "Booking or new slot is no longer available."}
                c.execute("UPDATE availability SET taken=0 WHERE provider_id=? AND date=? AND slot=?",
                          (b["provider_id"], b["scheduled_for"], b["slot"]))
                c.execute("UPDATE availability SET taken=1 WHERE provider_id=? AND date=? AND slot=?",
                          (b["provider_id"], data["date"], data["slot"]))
                c.execute("UPDATE bookings SET scheduled_for=?, slot=? WHERE booking_id=?",
                          (data["date"], data["slot"], b["booking_id"]))
                c.execute("UPDATE pending_actions SET status='executed' WHERE pending_id=?", (pending_id,))
                return {"ok": True, "kind": "reschedule", "booking_id": b["booking_id"], "date": data["date"], "slot": data["slot"]}
            return {"ok": False, "error": "unknown_kind"}
