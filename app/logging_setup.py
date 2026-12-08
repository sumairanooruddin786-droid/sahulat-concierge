"""Structured JSON-lines logging with a redaction filter (no PII reaches log files)."""
from __future__ import annotations

import json
import logging
import logging.handlers
from datetime import datetime

from . import config
from .pii import redact

_CONFIGURED = False


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(str(record.getMessage()))
        record.args = ()
        extra = getattr(record, "data", None)
        if isinstance(extra, dict):
            record.data = json.loads(redact(json.dumps(extra, ensure_ascii=False, default=str)))
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "level": record.levelname,
            "logger": record.name,
            "event": record.getMessage(),
        }
        data = getattr(record, "data", None)
        if data:
            payload.update(data)
        if record.exc_info:
            payload["exc"] = redact(self.formatException(record.exc_info))[:1500]
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging() -> logging.Logger:
    global _CONFIGURED
    log = logging.getLogger("sahulat")
    if _CONFIGURED:
        return log
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    log.propagate = False
    fh = logging.handlers.RotatingFileHandler(
        config.LOG_DIR / "concierge.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8"
    )
    fh.setFormatter(JsonFormatter())
    fh.addFilter(RedactFilter())
    sh = logging.StreamHandler()
    sh.setFormatter(JsonFormatter())
    sh.addFilter(RedactFilter())
    log.addHandler(fh)
    log.addHandler(sh)
    _CONFIGURED = True
    return log


def log_event(event: str, level: int = logging.INFO, **data) -> None:
    """log_event('tool_call', session='s1', tool='search_providers', ms=12)"""
    logging.getLogger("sahulat").log(level, event, extra={"data": data})


def tail(n: int = 100) -> list[dict]:
    path = config.LOG_DIR / "concierge.log"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    out = []
    for ln in lines:
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            out.append({"event": ln})
    return out
