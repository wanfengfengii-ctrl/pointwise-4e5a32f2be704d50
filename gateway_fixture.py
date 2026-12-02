import argparse
from contextlib import closing
from http.server import ThreadingHTTPServer
import os

from calls.http import GuideHandler, HTTPProblem, _expect
from calls.storage import open_database, write_transaction
import gateway_business
from gateway_business import create_gateway_schema
from gateway_facts import create_fact_schema, read_facts, record_fact


# Re-exported for callers that use the fact journal helpers directly.
__all__ = ['create_fact_schema', 'record_fact', 'read_facts', 'make_fact_server',
           'FactHandler']


class FactHandler(GuideHandler):
    def _gateway_policy(self):
        return getattr(self.server, 'gateway_policy', 'whole_batch')

    def _get(self, db, parts, query):
        if len(parts) == 2 and parts[0] == "facts" and parts[1].strip() and not query:
            return {"events": read_facts(db, parts[1])}
        if len(parts) == 3 and parts[0] == "gateway" and parts[1] == "calls" \
                and parts[2].strip() and not query:
            return 200, gateway_business.get_gateway_call(db, parts[2])
        raise HTTPProblem(404, "not_found", "unknown fixture endpoint")

    def _post(self, db, parts, payload):
        if len(parts) == 2 and parts[0] == "facts" and parts[1].strip():
            _expect(payload, "action_id", "kind", "value")
            return 200, record_fact(db, parts[1], **payload)

        if parts and parts[0] == "gateway" and len(parts) >= 2 and parts[1] == "calls":
            call_id = parts[2] if len(parts) > 2 else ''
            if len(parts) == 4 and parts[3] == "hangup":
                _expect(payload)
                return gateway_business.hangup_call(db, call_id, self._gateway_policy())
            if len(parts) == 6 and parts[3] == "batches":
                request_id = parts[4]
                operation = parts[5]
                if operation == "claim":
                    return gateway_business.claim_batch(
                        db, call_id, request_id, payload, self._gateway_policy())
                if operation == "start":
                    return gateway_business.start_action(db, call_id, request_id, payload)
        raise HTTPProblem(404, "not_found", "unknown fixture endpoint")

    def _send_json(self, status, result):
        if (self.command == "POST" and status == 200
                and self.headers.get("X-Fixture-Drop-Reply") == "1"):
            self.close_connection = True
            return
        super()._send_json(status, result)


def make_fact_server(database, port=0, policy=None):
    if policy is None:
        policy = os.environ.get("GATEWAY_POLICY", "whole_batch")
    if policy not in gateway_business.POLICIES:
        raise ValueError(f'unknown gateway policy: {policy!r}')
    with closing(open_database(database)) as db, write_transaction(db):
        create_fact_schema(db)
        create_gateway_schema(db)
    server = ThreadingHTTPServer(("127.0.0.1", port), FactHandler)
    server.database_path = database
    server.gateway_policy = policy
    return server


def main():
    parser = argparse.ArgumentParser(description="Synthetic telephone device fact journal")
    parser.add_argument("--database", required=True)
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--policy", choices=gateway_business.POLICIES,
                        default=os.environ.get("GATEWAY_POLICY", "whole_batch"),
                        help="fixed release policy announced on claim")
    args = parser.parse_args()
    with make_fact_server(args.database, args.port, args.policy) as server:
        print(f"Device listening on http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
