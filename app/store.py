"""SQLite persistence: schema, seeding from the Sahulat Data Pack, small query helpers."""
from __future__ import annotations

import csv
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers(
  customer_id TEXT PRIMARY KEY, full_name TEXT, gender TEXT, area TEXT, city TEXT, preferred_language TEXT);
CREATE TABLE IF NOT EXISTS services(
  service_id TEXT PRIMARY KEY, category TEXT, service_name TEXT, min_price_pkr INTEGER, max_price_pkr INTEGER);
CREATE TABLE IF NOT EXISTS providers(
  provider_id TEXT PRIMARY KEY, provider_name TEXT, service_id TEXT, category TEXT, areas_served TEXT,
  rating_avg REAL, years_experience INTEGER, verified INTEGER, joined_date TEXT);
CREATE TABLE IF NOT EXISTS availability(
  provider_id TEXT, date TEXT, slot TEXT, taken INTEGER DEFAULT 0, PRIMARY KEY(provider_id, date, slot));
CREATE TABLE IF NOT EXISTS bookings(
  booking_id TEXT PRIMARY KEY, customer_id TEXT, provider_id TEXT, service_id TEXT, area TEXT,
  booked_at TEXT, scheduled_for TEXT, slot TEXT, status TEXT, quoted_price_pkr INTEGER, channel TEXT,
  payment_method TEXT, session_id TEXT, notes TEXT);
CREATE INDEX IF NOT EXISTS ix_bookings_customer ON bookings(customer_id);
CREATE TABLE IF NOT EXISTS payments(
  payment_id TEXT PRIMARY KEY, booking_id TEXT, method TEXT, amount_pkr INTEGER, paid_at TEXT);
CREATE INDEX IF NOT EXISTS ix_payments_booking ON payments(booking_id);
CREATE TABLE IF NOT EXISTS wallets(customer_id TEXT PRIMARY KEY, balance_pkr INTEGER);
CREATE TABLE IF NOT EXISTS wallet_tx(
  id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT, session_id TEXT, booking_id TEXT,
  amount_pkr INTEGER, kind TEXT, ts TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY, customer_id TEXT, created_at TEXT, spend_pkr INTEGER DEFAULT 0, active_agent TEXT);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, agent TEXT, ts TEXT);
CREATE INDEX IF NOT EXISTS ix_messages_session ON messages(session_id);
CREATE TABLE IF NOT EXISTS memory(
  customer_id TEXT, key TEXT, value TEXT, updated_at TEXT, PRIMARY KEY(customer_id, key));
CREATE TABLE IF NOT EXISTS pending_actions(
  pending_id TEXT PRIMARY KEY, session_id TEXT, kind TEXT, payload TEXT, summary TEXT,
  amount_pkr INTEGER, status TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS traces(
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, turn_id INTEGER, seq INTEGER, ts TEXT,
  kind TEXT, agent TEXT, name TEXT, detail TEXT, latency_ms INTEGER, tokens_in INTEGER, tokens_out INTEGER,
  model TEXT);
CREATE INDEX IF NOT EXISTS ix_traces_session ON traces(session_id, turn_id);
CREATE TABLE IF NOT EXISTS tickets(
  ticket_id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id TEXT, session_id TEXT, booking_id TEXT,
  reason TEXT, urgency TEXT, status TEXT, created_at TEXT);
"""


class Store:
    """Thin sqlite3 wrapper: one short-lived connection per operation (safe across FastAPI threads)."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self.connect() as c:
            c.executescript(SCHEMA)

    def connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA foreign_keys=ON")
        return c

    def q(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        c = self.connect()
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def run(self, sql: str, args: tuple = ()) -> int:
        c = self.connect()
        try:
            cur = c.execute(sql, args)
            return cur.lastrowid
        finally:
            c.close()

    @contextmanager
    def tx(self):
        """Serialised write transaction (BEGIN IMMEDIATE) — used for booking/payment changes."""
        with self._lock:
            c = self.connect()
            try:
                c.execute("BEGIN IMMEDIATE")
                yield c
                c.execute("COMMIT")
            except Exception:
                c.execute("ROLLBACK")
                raise
            finally:
                c.close()

    # ---- seeding ---------------------------------------------------------------
    def seed_if_empty(self, data_dir: Path) -> bool:
        if self.one("SELECT 1 FROM customers LIMIT 1"):
            return False

        def rows(name):
            with open(Path(data_dir) / name, newline="", encoding="utf-8") as f:
                return list(csv.DictReader(f))

        c = self.connect()
        try:
            c.execute("BEGIN")
            # Data minimisation: email / phone are deliberately NOT imported into the app DB.
            c.executemany(
                "INSERT INTO customers VALUES(?,?,?,?,?,?)",
                [(r["customer_id"], r["full_name"], r["gender"], r["area"], r["city"], r["preferred_language"])
                 for r in rows("customers.csv")],
            )
            c.executemany(
                "INSERT INTO services VALUES(?,?,?,?,?)",
                [(r["service_id"], r["category"], r["service_name"], int(r["min_price_pkr"]), int(r["max_price_pkr"]))
                 for r in rows("services.csv")],
            )
            c.executemany(
                "INSERT INTO providers VALUES(?,?,?,?,?,?,?,?,?)",
                [(r["provider_id"], r["provider_name"], r["service_id"], r["category"], r["areas_served"],
                  float(r["rating_avg"]), int(r["years_experience"]), 1 if r["verified"] == "True" else 0,
                  r["joined_date"]) for r in rows("providers.csv")],
            )
            c.executemany(
                "INSERT OR IGNORE INTO availability(provider_id,date,slot,taken) VALUES(?,?,?,0)",
                [(r["provider_id"], r["date"], r["slot"]) for r in rows("provider_availability.csv")],
            )
            c.executemany(
                "INSERT INTO bookings(booking_id,customer_id,provider_id,service_id,area,booked_at,scheduled_for,"
                "slot,status,quoted_price_pkr,channel,payment_method,session_id,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(r["booking_id"], r["customer_id"], r["provider_id"], r["service_id"], r["area"], r["booked_at"],
                  r["scheduled_for"], None, r["status"], int(float(r["quoted_price_pkr"])), r["channel"],
                  None, None, None) for r in rows("bookings.csv")],
            )
            c.executemany(
                "INSERT INTO payments VALUES(?,?,?,?,?)",
                [(r["payment_id"], r["booking_id"], r["method"], int(float(r["amount_pkr"])), r["paid_at"])
                 for r in rows("payments.csv")],  # is_flagged_fraud intentionally not exposed to the app
            )
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        finally:
            c.close()
        return True
