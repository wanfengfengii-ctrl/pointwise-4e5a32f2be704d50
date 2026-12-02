import argparse
from contextlib import closing
from http.server import ThreadingHTTPServer
import json

from airing.receipts import RequestConflict
from calls.http import GuideHandler, HTTPProblem, _expect
from calls.storage import open_database, write_transaction


def create_fact_schema(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS device_facts ("
        "event_id INTEGER PRIMARY KEY, call_id TEXT NOT NULL, action_id TEXT NOT NULL, "
        "kind TEXT NOT NULL, value TEXT NOT NULL, UNIQUE (call_id, action_id))"
    )


def _fact(row):
    result = dict(row)
    result["value"] = json.loads(result["value"])
    return result


def read_facts(db, call_id):
    rows = db.execute(
        "SELECT * FROM device_facts WHERE call_id = ? ORDER BY event_id", (call_id,)
    )
    return [_fact(row) for row in rows]


def record_fact(db, call_id, action_id, kind, value):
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


class FactHandler(GuideHandler):
    def _get(self, db, parts, query):
        if len(parts) == 2 and parts[0] == "facts" and parts[1].strip() and not query:
            return {"events": read_facts(db, parts[1])}
        raise HTTPProblem(404, "not_found", "unknown fixture endpoint")

    def _post(self, db, parts, payload):
        if len(parts) == 2 and parts[0] == "facts" and parts[1].strip():
            _expect(payload, "action_id", "kind", "value")
            return 200, record_fact(db, parts[1], **payload)
        raise HTTPProblem(404, "not_found", "unknown fixture endpoint")

    def _send_json(self, status, result):
        if (self.command == "POST" and status == 200
                and self.headers.get("X-Fixture-Drop-Reply") == "1"):
            self.close_connection = True
            return
        super()._send_json(status, result)


def make_fact_server(database, port=0):
    with closing(open_database(database)) as db, write_transaction(db):
        create_fact_schema(db)
    server = ThreadingHTTPServer(("127.0.0.1", port), FactHandler)
    server.database_path = database
    return server


def main():
    parser = argparse.ArgumentParser(description="Synthetic telephone device fact journal")
    parser.add_argument("--database", required=True)
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    with make_fact_server(args.database, args.port) as server:
        print(f"Device listening on http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
