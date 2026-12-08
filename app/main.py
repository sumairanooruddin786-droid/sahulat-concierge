"""FastAPI app: JSON API + static frontend."""
from __future__ import annotations

import sqlite3

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config
from .agents import Concierge
from .llm import GroqLLM
from .logging_setup import log_event, setup_logging, tail
from .policy import PolicyIndex
from .store import Store


class SessionIn(BaseModel):
    customer_id: str = Field(min_length=3, max_length=10)


class ChatIn(BaseModel):
    session_id: str = Field(min_length=3, max_length=20)
    message: str = Field(default="", max_length=20000)  # length rule enforced (and traced) by the guardrail


class DecisionIn(BaseModel):
    session_id: str
    pending_id: str
    decision: str = Field(pattern="^(yes|no)$")


def create_app(store: Store | None = None, llm=None) -> FastAPI:
    setup_logging()
    store = store or Store(config.DB_PATH)
    seeded = store.seed_if_empty(config.DATA_DIR)
    policy = PolicyIndex(config.DATA_DIR / "sahulat_policies_faq.md")
    bot = Concierge(store, llm or GroqLLM(), policy)
    app = FastAPI(title="Sahulat Concierge", version="1.0")
    app.state.bot, app.state.store = bot, store
    log_event("app_start", seeded=seeded, llm_configured=bool(getattr(bot.llm, "configured", False)), model=config.MAIN_MODEL)

    @app.exception_handler(Exception)
    async def unhandled(_: Request, exc: Exception):
        log_event("unhandled_error", level=40, type=type(exc).__name__)
        return JSONResponse({"detail": "Something went wrong on our side. Nothing was booked or charged."}, status_code=500)

    @app.get("/api/health")
    def health():
        return {"ok": True, "llm_configured": bool(getattr(bot.llm, "configured", False)), "model": config.MAIN_MODEL,
                "router_model": config.ROUTER_MODEL, "spend_limit_pkr": config.SPEND_LIMIT_PKR, "now": config.now().isoformat()}

    @app.get("/api/customers")
    def customers(q: str = ""):
        q = q.strip()[:40]
        if not q:
            rows = store.q("SELECT customer_id,full_name,area,preferred_language FROM customers ORDER BY customer_id LIMIT 12")
        elif q.upper().startswith("B") and q[1:].isdigit():
            rows = store.q("SELECT c.customer_id,c.full_name,c.area,c.preferred_language FROM bookings b "
                           "JOIN customers c ON c.customer_id=b.customer_id WHERE b.booking_id=?", (q.upper(),))
        else:
            like = f"%{q}%"
            rows = store.q("SELECT customer_id,full_name,area,preferred_language FROM customers WHERE full_name LIKE ? "
                           "OR customer_id LIKE ? OR area LIKE ? ORDER BY customer_id LIMIT 12", (like, like, like))
        return [dict(r) for r in rows]

    @app.post("/api/session")
    def new_session(body: SessionIn):
        try:
            sid = bot.create_session(body.customer_id.upper())
        except KeyError:
            raise HTTPException(404, "Unknown customer")
        return bot.session_view(sid)

    @app.get("/api/session/{sid}")
    def get_session(sid: str):
        try:
            return bot.session_view(sid)
        except KeyError:
            raise HTTPException(404, "Unknown session")

    @app.post("/api/chat")
    def chat(body: ChatIn):
        try:
            return bot.handle_message(body.session_id, body.message)
        except KeyError:
            raise HTTPException(404, "Unknown session")

    @app.post("/api/decision")
    def decision(body: DecisionIn):
        try:
            return bot.handle_decision(body.session_id, body.pending_id, body.decision)
        except KeyError:
            raise HTTPException(404, "Unknown session")

    @app.get("/api/traces/{sid}")
    def traces(sid: str, limit: int = 300):
        rows = store.q("SELECT turn_id,seq,ts,kind,agent,name,detail,latency_ms,tokens_in,tokens_out,model FROM traces "
                       "WHERE session_id=? ORDER BY id DESC LIMIT ?", (sid, min(limit, 1000)))
        return [dict(r) for r in reversed(rows)]

    @app.get("/api/logs")
    def logs(n: int = 80):
        return tail(min(max(n, 1), 500))

    @app.get("/api/metrics")
    def metrics():
        r = store.one("SELECT COUNT(DISTINCT session_id||'-'||turn_id) turns, COUNT(*) events, "
                      "SUM(CASE WHEN kind='llm_call' OR (kind='route' AND tokens_in>0) THEN 1 ELSE 0 END) llm_calls, "
                      "COALESCE(SUM(tokens_in),0) tin, COALESCE(SUM(tokens_out),0) tout, "
                      "COALESCE(AVG(CASE WHEN kind='llm_call' THEN latency_ms END),0) avg_llm_ms FROM traces")
        return dict(r)

    app.mount("/static", StaticFiles(directory=config.STATIC_DIR), name="static")

    @app.get("/")
    def index():
        return FileResponse(config.STATIC_DIR / "index.html")

    return app


app = create_app() if not __import__("os").getenv("SAHULAT_NO_AUTOAPP") else None
