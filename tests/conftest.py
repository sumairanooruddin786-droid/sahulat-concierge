import json
import os
import shutil
import sys
from pathlib import Path

import pytest

os.environ["SAHULAT_NO_AUTOAPP"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402
from app.agents import Concierge  # noqa: E402
from app.llm import LLMResult, ScriptedLLM  # noqa: E402
from app.policy import PolicyIndex  # noqa: E402
from app.store import Store  # noqa: E402


@pytest.fixture(scope="session")
def template_db(tmp_path_factory):
    p = tmp_path_factory.mktemp("tpl") / "tpl.db"
    Store(p).seed_if_empty(config.DATA_DIR)
    return p


@pytest.fixture(scope="session")
def policy():
    return PolicyIndex(config.DATA_DIR / "sahulat_policies_faq.md")


@pytest.fixture
def env(monkeypatch, tmp_path, template_db):
    monkeypatch.setenv("APP_NOW", "2026-12-06T10:00:00")
    db = tmp_path / "t.db"
    shutil.copy(template_db, db)
    monkeypatch.setattr(config, "LOG_DIR", tmp_path / "logs")
    return Store(db)


def route(r: str, reply: str = "") -> LLMResult:
    return LLMResult(content=json.dumps({"route": r, "reply": reply}), tokens_in=50, tokens_out=5)


@pytest.fixture
def make_bot(env, policy):
    def _make(script, area="DHA"):
        cust = env.q("SELECT * FROM customers WHERE area=? ORDER BY customer_id LIMIT 1", (area,))[0]
        llm = ScriptedLLM(script)
        bot = Concierge(env, llm, policy)
        sid = bot.create_session(cust["customer_id"])
        return bot, llm, sid, cust
    return _make
