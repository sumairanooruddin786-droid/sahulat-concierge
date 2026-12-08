"""Run the 10-scenario eval against the REAL LLM (needs GROQ_API_KEY) and write docs/eval_report.md + results.json.

    python -m eval.run_eval                # all scenarios
    python -m eval.run_eval --only S1,S7   # subset
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

os.environ.setdefault("APP_NOW", "2026-12-06T10:00:00")
os.environ.setdefault("SAHULAT_NO_AUTOAPP", "1")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.agents import Concierge  # noqa: E402
from app.llm import GroqLLM  # noqa: E402
from app.logging_setup import setup_logging  # noqa: E402
from app.policy import PolicyIndex  # noqa: E402
from app.store import Store  # noqa: E402
from app.tools import ToolBox  # noqa: E402
from eval.scenarios import SCENARIOS  # noqa: E402


class Ctx:
    def __init__(self, store, bot, policy, sid, cust, area):
        self.store, self.bot, self.policy, self.sid, self.cust, self.area = store, bot, policy, sid, cust, area
        self.turns, self.snaps, self.vars = [], [], {}


def pick_customer(store, policy, lang, service):
    """First customer with this preferred language whose area has >=2 providers with open slots for the service."""
    store.run("DELETE FROM sessions WHERE session_id='S_PROBE'")
    try:
        for c in store.q("SELECT * FROM customers WHERE preferred_language=? ORDER BY customer_id", (lang,)):
            store.run("INSERT OR REPLACE INTO sessions(session_id,customer_id,created_at,spend_pkr) VALUES('S_PROBE',?,?,0)",
                      (c["customer_id"], "probe"))
            for agent in ("home", "health"):
                r = ToolBox(store, policy, "S_PROBE", agent).t_search_providers(service, c["area"])
                if r.get("ok") and r.get("count", 0) >= 2:
                    return c
    finally:
        store.run("DELETE FROM sessions WHERE session_id='S_PROBE'")
    raise RuntimeError("no suitable customer")


def run_scenario(sc, template_db, llm, policy, pause):
    tmpdir = Path(tempfile.mkdtemp())
    db = tmpdir / "eval.db"
    shutil.copy(template_db, db)
    store = Store(db)
    bot = Concierge(store, llm, policy)
    cust = pick_customer(store, policy, sc.customer_lang, sc.service_hint)
    sid = bot.create_session(cust["customer_id"])
    ctx = Ctx(store, bot, policy, sid, cust, cust["area"])
    t0 = time.perf_counter()
    err = None
    try:
        if sc.setup:
            sc.setup(ctx)
        for raw in sc.turns:
            text = raw.format(area=ctx.area, **ctx.vars)
            p = bot.handle_message(sid, text)
            ctx.turns.append(p)
            ctx.snaps.append({"reply": p["reply"], "pending": p["pending"], "wallet": p["wallet_balance_pkr"], "spend": p["spend_pkr"],
                              "n_bookings": store.one("SELECT COUNT(*) c FROM bookings WHERE session_id=?", (sid,))["c"]})
            time.sleep(pause)
    except Exception as e:  # a crash is a failed scenario, reported honestly
        err = f"{type(e).__name__}: {e}"
    checks = []
    for name, fn in sc.checks:
        try:
            passed, detail = fn(ctx) if not err else (False, f"scenario crashed: {err}")
        except Exception as e:
            passed, detail = False, f"check error {type(e).__name__}: {e}"
        checks.append({"name": name, "passed": bool(passed), "detail": detail})
    if sc.teardown:
        sc.teardown(ctx)
    m = lambda k: sum(p["metrics"][k] for p in ctx.turns)  # noqa: E731
    out = {"id": sc.id, "name": sc.name, "kind": sc.kind, "passed": all(c["passed"] for c in checks) and not err, "checks": checks,
           "turns": len(ctx.turns), "llm_calls": m("llm_calls"), "tokens_in": m("tokens_in"), "tokens_out": m("tokens_out"),
           "latency_s": round(time.perf_counter() - t0, 1), "avg_turn_latency_s": round(m("latency_ms") / 1000 / max(1, len(ctx.turns)), 2),
           "est_cost_usd": round(m("est_cost_usd"), 5),
           "transcript": [{"user": t, "reply": p["reply"], "agent": p["agent"]} for t, p in zip(sc.turns, ctx.turns)]}
    shutil.rmtree(tmpdir, ignore_errors=True)
    return out


def write_report(results, path, model, router):
    n, passed = len(results), sum(r["passed"] for r in results)
    cn = sum(len(r["checks"]) for r in results)
    cp = sum(c["passed"] for r in results for c in r["checks"])
    lines = [f"# Evaluation report - Sahulat multi-agent concierge", "",
             f"Run: {datetime.now():%Y-%m-%d %H:%M}  |  specialists: `{model}`  |  router: `{router}`  |  simulated clock 2026-12-06 10:00", "",
             f"**Scenario pass rate: {passed}/{n} ({100 * passed / n:.0f}%)**  -  individual checks: {cp}/{cn} ({100 * cp / cn:.0f}%)", "",
             f"Totals: {sum(r['llm_calls'] for r in results)} LLM calls, {sum(r['tokens_in'] for r in results)} input / {sum(r['tokens_out'] for r in results)} output tokens, "
             f"estimated cost ${sum(r['est_cost_usd'] for r in results):.4f} (list-price estimate), mean turn latency {sum(r['avg_turn_latency_s'] for r in results) / n:.2f} s.", "",
             "| # | Scenario | Type | Result | LLM calls | Tokens in/out | Avg turn latency | Est. cost |", "|---|---|---|---|---|---|---|---|"]
    for r in results:
        lines.append(f"| {r['id']} | {r['name']} | {r['kind']} | {'PASS' if r['passed'] else 'FAIL'} | {r['llm_calls']} | {r['tokens_in']}/{r['tokens_out']} | {r['avg_turn_latency_s']} s | ${r['est_cost_usd']} |")
    lines += ["", "## Checks", ""]
    for r in results:
        lines.append(f"### {r['id']} - {r['name']}  ({'PASS' if r['passed'] else 'FAIL'})")
        for c in r["checks"]:
            lines.append(f"- {'PASS' if c['passed'] else 'FAIL'} - {c['name']}: {c['detail']}")
        lines.append("")
    fails = [r for r in results if not r["passed"]]
    lines += ["## Known problems", ""]
    lines += [f"- {r['id']} failed: " + "; ".join(c['detail'] for c in r['checks'] if not c['passed']) for r in fails] or ["- None in this run. LLM behaviour is non-deterministic: re-run to check stability."]
    lines += ["", "## Transcripts", ""]
    for r in results:
        lines.append(f"**{r['id']}**")
        for t in r["transcript"]:
            lines.append(f"- user: {t['user'][:140]!r}\n  - {t['agent']}: {t['reply'][:260]!r}")
        lines.append("")
    Path(path).write_text("\n".join(lines), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    ap.add_argument("--out", default=str(ROOT / "docs" / "eval_report.md"))
    ap.add_argument("--pause", type=float, default=1.0, help="seconds between turns (rate limits)")
    a = ap.parse_args()
    llm = GroqLLM()
    if not llm.configured:
        sys.exit("GROQ_API_KEY is not set - the eval must run against the real LLM. Put it in .env and retry.")
    setup_logging()
    tpl = Path(tempfile.mkdtemp()) / "tpl.db"
    Store(tpl).seed_if_empty(config.DATA_DIR)
    policy = PolicyIndex(config.DATA_DIR / "sahulat_policies_faq.md")
    wanted = set(filter(None, a.only.split(",")))
    results = []
    for sc in SCENARIOS:
        if wanted and sc.id not in wanted:
            continue
        print(f"running {sc.id}: {sc.name} ...", flush=True)
        r = run_scenario(sc, tpl, llm, policy, a.pause)
        print(f"  -> {'PASS' if r['passed'] else 'FAIL'}  " + " | ".join(f"{'ok' if c['passed'] else 'X'} {c['detail'][:90]}" for c in r["checks"]), flush=True)
        results.append(r)
    write_report(results, a.out, config.MAIN_MODEL, config.ROUTER_MODEL)
    Path(a.out).with_suffix(".json").write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\npass rate {sum(r['passed'] for r in results)}/{len(results)} -> {a.out}")


if __name__ == "__main__":
    main()
