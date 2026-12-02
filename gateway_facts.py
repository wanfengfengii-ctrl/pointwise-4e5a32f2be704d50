"""Synthetic telephony device fact journal.

The gateway persists the raw facts handed to it by the callers: action starts
and hangup originals, stored verbatim.  Each call's action ids are deduplicated;
the same action with the same content returns the original fact, while changed
content conflicts.  Reopening the same database reads facts back in event order.
"""
import json
import sqlite3

from airing.receipts import RequestConflict


def create_fact_schema(db: sqlite3.Connection) -> None:
    db.execute(
        "CREATE TABLE IF NOT EXISTS device_facts ("
        "event_id INTEGER PRIMARY KEY, call_id TEXT NOT NULL, action_id TEXT NOT NULL, "
        "kind TEXT NOT NULL, value TEXT NOT NULL, UNIQUE (call_id, action_id))"
    )


def _fact(row: sqlite3.Row) -> dict:
    result = dict(row)
    result["value"] = json.loads(result["value"])
    return result


def read_facts(db: sqlite3.Connection, call_id: str) -> list[dict]:
    rows = db.execute(
        "SELECT * FROM device_facts WHERE call_id = ? ORDER BY event_id", (call_id,)
    )
    return [_fact(row) for row in rows]


def record_fact(db: sqlite3.Connection, call_id: str, action_id: str, kind: str,
                value: dict) -> dict:
    if not all(isinstance(item, str) and item.strip() for item in (call_id, action_id)):
        raise ValueError("call_id and action_id must be nonempty strings")
    if kind not in ("start", "hangup") or not isinstance(value, dict):
        raise ValueError("expected start or hangup and an object value")
    document = json.dumps(value, sort_keys=True, allow_nan=False)
    prior = db.execute(
        "SELECT * FROM device_facts WHERE call_id = ? AND action_id = ?", (call_id, action_id)
    ).fetchone()
    if prior is not None:
        if (prior["kind"], prior["value"]) != (kind, document):
            raise RequestConflict("the action already has a different fact")
        return _fact(prior)
    inserted = db.execute(
        "INSERT INTO device_facts (call_id, action_id, kind, value) VALUES (?, ?, ?, ?)",
        (call_id, action_id, kind, document),
    )
    return {"event_id": inserted.lastrowid, "call_id": call_id, "action_id": action_id,
            "kind": kind, "value": json.loads(document)}
