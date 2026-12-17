"""Run log: every audit event is also written as one JSON line.

The log is the evidence trail for a run. It records actors, tool calls (with latency),
confirmations, writes and refusals. It never records tokens or API keys.
"""

from __future__ import annotations

import logging
from pathlib import Path

from app.config import get_settings

ROOT = Path(__file__).resolve().parents[1]
_CONFIGURED = False


def configure_logging() -> None:
    """Attach a JSON-lines file handler to the audit logger (idempotent)."""
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True
    logger = logging.getLogger("irrigation.audit")
    logger.setLevel(logging.INFO)
    log_file = get_settings().log_file.strip()
    if not log_file:
        return
    path = Path(log_file)
    if not path.is_absolute():
        path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter('{"ts": "%(asctime)s", "log": %(message)s}'))
    logger.addHandler(handler)
