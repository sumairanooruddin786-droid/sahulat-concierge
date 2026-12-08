"""Central configuration. Everything tunable lives here; secrets only come from env / .env (never committed)."""
from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    env = BASE_DIR / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

DATA_DIR = Path(os.getenv("SAHULAT_DATA_DIR", BASE_DIR / "data"))
DB_PATH = Path(os.getenv("SAHULAT_DB", BASE_DIR / "storage" / "sahulat.db"))
LOG_DIR = Path(os.getenv("SAHULAT_LOG_DIR", BASE_DIR / "logs"))
STATIC_DIR = BASE_DIR / "static"

# --- LLM (Groq, OpenAI-compatible endpoint) ---------------------------------
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_BASE_URL = os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")
MAIN_MODEL = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile")      # specialists (tool calling)
ROUTER_MODEL = os.getenv("GROQ_ROUTER_MODEL", "llama-3.1-8b-instant")  # orchestrator (cheap/fast routing)

# Estimated list prices, USD per 1M tokens (input, output). Used ONLY for the cost estimate.
MODEL_PRICES = {
    "llama-3.3-70b-versatile": (0.59, 0.79),
    "llama-3.1-8b-instant": (0.05, 0.08),
}

# --- Guardrails ---------------------------------------------------------------
SPEND_LIMIT_PKR = int(os.getenv("SESSION_SPEND_LIMIT_PKR", "15000"))  # per chat session
WALLET_START_PKR = int(os.getenv("WALLET_START_PKR", "20000"))        # simulated wallet
PENDING_TTL_MIN = 15
MAX_MESSAGE_CHARS = 1500
MAX_TOOL_ITERS = 6
MAX_HANDOFFS = 2
HISTORY_TURNS = 10
LATE_FEE_HOME_PKR = 200  # policy: late cancellation fee for home services

# --- Simulated clock ------------------------------------------------------------
# The data pack's availability covers 6-12 Dec 2026. During that window we use the real clock;
# otherwise (or when APP_NOW is set) a fixed anchor is used so the demo/tests stay deterministic.
DATA_WINDOW = (date(2026, 12, 6), date(2026, 12, 12))


def now() -> datetime:
    fixed = os.getenv("APP_NOW")
    if fixed:
        return datetime.fromisoformat(fixed)
    real = datetime.now()
    if DATA_WINDOW[0] <= real.date() <= DATA_WINDOW[1]:
        return real.replace(microsecond=0)
    return datetime(2026, 12, 6, 9, 0)


def estimate_cost_usd(model: str, tokens_in: int, tokens_out: int) -> float:
    pin, pout = MODEL_PRICES.get(model, MODEL_PRICES["llama-3.3-70b-versatile"])
    return (tokens_in * pin + tokens_out * pout) / 1_000_000
