"""SQLite persistence for the simulated greenhouse database.

The in-memory store stays the working copy. `save_store` writes all of it to SQLite
in one transaction, so every confirmed simulated irrigation, token, audit event and
session survives a restart and can be inspected with any SQLite client.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from app.core.models import (
    AuditEvent,
    ChatSession,
    ConfirmationToken,
    IrrigationPlan,
    IrrigationRecord,
    SensorReading,
    SiteProfile,
    SystemStatus,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS profiles(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS readings(
  id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, ts TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS irrigation_records(
  id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, ts TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plans(
  id TEXT PRIMARY KEY, profile_id TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tokens(
  id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, used INTEGER NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS statuses(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit_events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, ts TEXT NOT NULL,
  event_type TEXT NOT NULL, profile_id TEXT NOT NULL, actor TEXT NOT NULL,
  status TEXT NOT NULL, data TEXT NOT NULL);
"""

TABLES = (
    "profiles", "readings", "irrigation_records", "plans", "tokens", "operations",
    "statuses", "sessions", "audit_events",
)


def _dump(model) -> str:
    return model.model_dump_json()


def connect(path: str | Path) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def save_store(store, path: str | Path) -> None:
    with closing(connect(path)) as conn, conn:
        for table in TABLES:
            conn.execute(f"DELETE FROM {table}")
        conn.executemany(
            "INSERT INTO profiles VALUES (?,?)",
            [(pid, _dump(p)) for pid, p in store.profiles.items()],
        )
        for pid, rows in store.readings.items():
            conn.executemany(
                "INSERT INTO readings VALUES (?,?,?,?)",
                [(f"{pid}|{i:06d}", pid, r.timestamp.isoformat(), _dump(r)) for i, r in enumerate(rows)],
            )
        for pid, rows in store.irrigation_records.items():
            conn.executemany(
                "INSERT INTO irrigation_records VALUES (?,?,?,?)",
                [(r.operation_id, pid, r.timestamp.isoformat(), _dump(r)) for r in rows],
            )
        conn.executemany(
            "INSERT INTO plans VALUES (?,?,?,?)",
            [(p.plan_id, p.profile_id, p.status.value, _dump(p)) for p in store.plans.values()],
        )
        conn.executemany(
            "INSERT INTO tokens VALUES (?,?,?,?)",
            [(t.token_id, t.plan_id, int(t.used), _dump(t)) for t in store.tokens.values()],
        )
        conn.executemany(
            "INSERT INTO operations VALUES (?)", [(op,) for op in sorted(store.used_operations)]
        )
        conn.executemany(
            "INSERT INTO statuses VALUES (?,?)",
            [(pid, _dump(s)) for pid, s in store.statuses.items()],
        )
        conn.executemany(
            "INSERT INTO sessions VALUES (?,?)",
            [(sid, _dump(s)) for sid, s in store.sessions.items()],
        )
        conn.executemany(
            "INSERT INTO audit_events(id, ts, event_type, profile_id, actor, status, data) "
            "VALUES (?,?,?,?,?,?,?)",
            [
                (e.event_id, e.timestamp.isoformat(), e.event_type, e.profile_id, e.actor, e.status, _dump(e))
                for e in store.audit_events
            ],
        )
        meta = {
            "simulation_now": store.simulation_now.isoformat() if store.simulation_now else "",
            "weather_summaries": json.dumps(store.weather_summaries, ensure_ascii=False),
            "faults": json.dumps(store.faults),
            "hardware_faults": json.dumps(store.hardware_faults),
        }
        conn.execute("DELETE FROM meta")
        conn.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))


def load_store(path: str | Path):
    """Rebuild an InMemoryStore from a database written by `save_store`."""
    from app.agent.workflow import InMemoryStore

    store = InMemoryStore()
    with closing(connect(path)) as conn:
        for row in conn.execute("SELECT data FROM profiles"):
            store.add_profile(SiteProfile.model_validate_json(row["data"]))
        for row in conn.execute("SELECT profile_id, data FROM readings ORDER BY id"):
            store.readings.setdefault(row["profile_id"], []).append(
                SensorReading.model_validate_json(row["data"])
            )
        for row in conn.execute("SELECT profile_id, data FROM irrigation_records ORDER BY ts"):
            store.irrigation_records.setdefault(row["profile_id"], []).append(
                IrrigationRecord.model_validate_json(row["data"])
            )
        for row in conn.execute("SELECT data FROM plans"):
            plan = IrrigationPlan.model_validate_json(row["data"])
            store.plans[plan.plan_id] = plan
        for row in conn.execute("SELECT data FROM tokens"):
            token = ConfirmationToken.model_validate_json(row["data"])
            store.tokens[token.token_id] = token
        store.used_operations = {row["id"] for row in conn.execute("SELECT id FROM operations")}
        for row in conn.execute("SELECT id, data FROM statuses"):
            store.statuses[row["id"]] = SystemStatus.model_validate_json(row["data"])
        for row in conn.execute("SELECT data FROM sessions"):
            session = ChatSession.model_validate_json(row["data"])
            store.sessions[session.session_id] = session
        store.audit_events = [
            AuditEvent.model_validate_json(row["data"])
            for row in conn.execute("SELECT data FROM audit_events ORDER BY seq")
        ]
        meta = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM meta")}
    if meta.get("simulation_now"):
        store.simulation_now = datetime.fromisoformat(meta["simulation_now"])
    store.weather_summaries = json.loads(meta.get("weather_summaries", "{}"))
    store.faults = json.loads(meta.get("faults", "{}"))
    store.hardware_faults = json.loads(meta.get("hardware_faults", "{}"))
    store.persist_path = str(path)
    return store
