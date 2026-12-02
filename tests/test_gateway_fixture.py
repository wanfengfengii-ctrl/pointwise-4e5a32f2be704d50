from contextlib import closing
from http.client import HTTPConnection, RemoteDisconnected
import json
from threading import Thread
import unittest

from gateway_fixture import make_fact_server
from tests.support import GuideFixture


class DeviceFixture(GuideFixture):
    def start(self):
        self.server = make_fact_server(self.database)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()


class DeviceFactTests(unittest.TestCase):
    def test_lost_response_and_separate_restart(self):
        with DeviceFixture() as device:
            path = "/facts/listener"
            first = {"action_id": "first", "kind": "start", "value": {"revision_id": "z-boat"}}
            with closing(HTTPConnection("127.0.0.1", device.server.server_port, timeout=5)) as client:
                client.request("POST", path, json.dumps(first).encode("utf-8"), {
                    "Content-Type": "application/json", "X-Fixture-Drop-Reply": "1",
                })
                with self.assertRaises(RemoteDisconnected):
                    client.getresponse()
            first_fact, = device.checked("GET", path)["events"]
            self.assertEqual(first_fact["action_id"], first["action_id"])
            self.assertEqual(first_fact["value"], first["value"])
            end_fact = device.checked("POST", path, {
                "action_id": "end", "kind": "hangup", "value": {},
            })
            self.assertLess(first_fact["event_id"], end_fact["event_id"])
            device.restart()
            self.assertEqual(device.checked("POST", path, first), first_fact)
            changed = dict(first, value={"revision_id": "a-hall"})
            device.checked("POST", path, changed, status=409)
            self.assertEqual(device.checked("GET", path)["events"], [first_fact, end_fact])
            self.assertEqual(device.checked("GET", "/facts/another-call"), {"events": []})
