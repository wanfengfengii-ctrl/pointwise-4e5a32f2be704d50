import argparse

from calls.http import GuideHandler, make_server


class RuntimeHandler(GuideHandler):
    def _get(self, db, parts, query):
        if parts == ("health",) and not query:
            return {"ready": True}
        return super()._get(db, parts, query)


def main():
    parser = argparse.ArgumentParser(description="Start the telephone guide API")
    parser.add_argument("--database", required=True)
    parser.add_argument("--host", choices=("127.0.0.1",), default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--gateway-url", default=None,
                        help="base URL of the telephony gateway")
    args = parser.parse_args()
    with make_server(args.database, args.port, RuntimeHandler,
                     args.gateway_url) as server:
        print(f"Guide listening on http://{args.host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
