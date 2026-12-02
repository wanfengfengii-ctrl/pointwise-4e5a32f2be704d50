"""End-to-end tests for the optional gateway playback mode.

These tests run the guide API and the gateway business/fact port as two
in-process servers with independent SQLite databases, exactly as the deployed
loopback setup (see GATEWAY.md).
"""
import json
from http.client import HTTPConnection, RemoteDisconnected
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from threading import Thread

from calls.http import GuideHandler, make_server
from gateway_fixture import make_fact_server
from tests.support import sample


class HttpClient:
    def __init__(self, port):
        self.port = port

    def request(self, method, path, payload=None, headers=None, drop_reply=False):
        headers = dict(headers or {})
        body = None
        if payload is not None:
            body = json.dumps(payload).encode('utf-8')
            headers.setdefault('Content-Type', 'application/json')
        if drop_reply:
            headers['X-Fixture-Drop-Reply'] = '1'
        connection = HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            connection.request(method, path, body, headers)
            try:
                response = connection.getresponse()
                raw = response.read()
                status = response.status
            except RemoteDisconnected:
                return 'dropped', None
            document = json.loads(raw.decode('utf-8')) if raw else {}
            return status, document
        except (OSError, RemoteDisconnected) as error:
            return 'dropped', {'detail': str(error)}
        finally:
            connection.close()


class DroppingGuideHandler(GuideHandler):
    """Drops the reply after the handler committed, simulating a lost answer."""

    def _send_json(self, status, result):
        if (self.command == 'POST' and 200 <= status < 300
                and self.headers.get('X-Test-Drop-Reply') == '1'):
            self.close_connection = True
            return
        super()._send_json(status, result)


class GatewayStack:
    def __init__(self, policy='whole_batch', guide_handler=GuideHandler):
        self.temporary = TemporaryDirectory(prefix='ferry-gateway-')
        root = Path(self.temporary.name)
        self.guide_db = root / 'museum.sqlite3'
        self.device_db = root / 'device.sqlite3'
        self.policy = policy
        self.guide_handler_class = guide_handler
        self.gw_server = None
        self.gw_thread = None
        self.guide_server = None
        self.guide_thread = None
        self.gw = None
        self.guide = None

    def __enter__(self):
        self.start_gateway()
        self.start_guide()
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.stop_guide()
        self.stop_gateway()
        self.temporary.cleanup()

    @property
    def gateway_url(self):
        return f'http://127.0.0.1:{self.gw_server.server_port}'

    def start_gateway(self):
        self.gw_server = make_fact_server(str(self.device_db), 0, policy=self.policy)
        self.gw_thread = Thread(target=self.gw_server.serve_forever,
                                kwargs={'poll_interval': 0.02}, daemon=True)
        self.gw_thread.start()
        self.gw = HttpClient(self.gw_server.server_port)

    def stop_gateway(self):
        if self.gw_server is not None:
            self.gw_server.shutdown()
            self.gw_server.server_close()
            self.gw_thread.join(timeout=5)
            self.gw_server = None
            self.gw_thread = None

    def restart_gateway(self, policy=None):
        self.stop_gateway()
        if policy is not None:
            self.policy = policy
        self.start_gateway()
        if self.guide_server is not None:
            self.guide_server.gateway_url = self.gateway_url

    def start_guide(self):
        self.guide_server = make_server(str(self.guide_db), 0,
                                        handler_class=self.guide_handler_class,
                                        gateway_url=self.gateway_url)
        self.guide_thread = Thread(target=self.guide_server.serve_forever,
                                  kwargs={'poll_interval': 0.02}, daemon=True)
        self.guide_thread.start()
        self.guide = HttpClient(self.guide_server.server_port)

    def stop_guide(self):
        if self.guide_server is not None:
            self.guide_server.shutdown()
            self.guide_server.server_close()
            self.guide_thread.join(timeout=5)
            self.guide_server = None
            self.guide_thread = None

    def restart_guide(self):
        self.stop_guide()
        self.start_guide()

    def install(self, edition_id='ferry-day'):
        fixture = sample()
        for interview in fixture['interviews']:
            status, result = self.guide.request('POST', '/interviews', interview)
            assert status == 201, (status, result)
        for recording in fixture['recordings']:
            status, result = self.guide.request('POST', '/recordings', recording)
            assert status == 201, (status, result)
        status, result = self.guide.request('POST', '/drafts/waterfront', fixture['draft'])
        assert status == 200, (status, result)
        status, edition = self.guide.request(
            'POST', '/drafts/waterfront/publish', {'edition_id': edition_id})
        assert status == 201, (status, edition)
        return edition

    # --- guide helpers ---
    def open_call(self, call_id='listener', tick=10, mode='gateway',
                  edition_id='ferry-day'):
        return self.guide.request('POST', '/calls', {
            'call_id': call_id, 'edition_id': edition_id, 'tick': tick, 'mode': mode})

    def keys(self, request_id, tick, digits, call_id='listener', headers=None):
        return self.guide.request('POST', f'/calls/{call_id}/keys', {
            'request_id': request_id, 'tick': tick, 'digits': digits}, headers=headers)

    def batch(self, request_id, call_id='listener'):
        return self.guide.request('GET', f'/calls/{call_id}/batches/{request_id}')

    def close(self, request_id, call_id='listener'):
        return self.guide.request('POST', f'/calls/{call_id}/close', {'request_id': request_id})

    def history(self, selector='', call_id='listener'):
        path = f'/calls/{call_id}/history' + (f'?{selector}' if selector else '')
        return self.guide.request('GET', path)

    def call_state(self, call_id='listener'):
        return self.guide.request('GET', f'/calls/{call_id}')

    # --- gateway helpers ---
    def claim(self, request_id, call_id='listener', payload=None):
        return self.gw.request('POST',
                               f'/gateway/calls/{call_id}/batches/{request_id}/claim',
                               {} if payload is None else payload)

    def start_action(self, request_id, action_id, call_id='listener', drop=False):
        return self.gw.request('POST',
                               f'/gateway/calls/{call_id}/batches/{request_id}/start',
                               {'action_id': action_id}, drop_reply=drop)

    def hangup(self, call_id='listener'):
        return self.gw.request('POST', f'/gateway/calls/{call_id}/hangup', {})

    def gateway_call(self, call_id='listener'):
        return self.gw.request('GET', f'/gateway/calls/{call_id}')


class GatewayCase(unittest.TestCase):
    def setUp(self):
        self.stack = GatewayStack()
        self.stack.__enter__()
        self.addCleanup(self.stack.__exit__, None, None, None)
        self.stack.install()


class WalkthroughTruncatedTests(GatewayCase):
    """The exact GATEWAY.md listener walkthrough: 127, ferry starts then the
    reply is lost, hangup truncates the batch to the ferry prefix."""

    def test_wrong_batch_rejected_without_gateway_activity(self):
        opened_status, opened = self.stack.open_call()
        self.assertEqual(opened_status, 201)
        self.assertEqual(opened['mode'], 'gateway')
        self.assertEqual(opened['airings'][0]['kind'], 'menu')

        status, wrong = self.stack.keys('wrong', 11, '128')
        self.assertEqual(status, 422, wrong)
        self.assertEqual(wrong['error'], 'invalid_input')

        status, gateway = self.stack.gateway_call('listener')
        self.assertEqual(status, 404, gateway)

        status, state = self.stack.call_state()
        self.assertEqual(status, 200)
        self.assertEqual(state['tick'], 10)
        self.assertEqual(state['current_menu'], 'root')
        self.assertEqual(state['window']['announcement_id'], opened['announcement_id'])
        self.assertEqual((state['window']['prefix'], state['window']['deadline']), ('', 14))

    def test_listener_truncated_after_ferry(self):
        _, opened = self.stack.open_call()
        status, listen = self.stack.keys('listen', 11, '127')
        self.assertEqual(status, 202, listen)
        self.assertEqual(listen['status'], 'pending')
        self.assertEqual(listen['airings'], [])

        status, claim = self.stack.claim('listen')
        self.assertEqual(status, 200, claim)
        self.assertEqual(claim['policy'], 'whole_batch')
        self.assertEqual(len(claim['action_ids']), 2)
        boat_id, tide_id = claim['action_ids']
        self.assertEqual(boat_id, 'listen-0')
        self.assertEqual(tide_id, 'listen-1')

        # The gateway starts the ferry; its reply is lost after the fact is saved.
        dropped = self.stack.start_action('listen', boat_id, drop=True)
        self.assertEqual(dropped[0], 'dropped', dropped)

        # The guide end stops; the gateway still records hangup and replays.
        self.stack.stop_guide()
        status, hangup = self.stack.hangup()
        self.assertEqual(status, 200, hangup)
        self.assertIsInstance(hangup['event_id'], int)

        status, boat_replay = self.stack.start_action('listen', boat_id)
        self.assertEqual(status, 200, boat_replay)
        self.assertEqual(boat_replay['action_id'], boat_id)
        self.assertEqual(boat_replay['kind'], 'recording')
        self.assertEqual(boat_replay['revision_id'], 'z-boat')

        status, gw_call = self.stack.gateway_call()
        self.assertEqual(status, 200)
        self.assertEqual([a['action_id'] for a in gw_call['airings']], [boat_id])
        self.assertEqual(boat_replay['event_id'], gw_call['airings'][0]['event_id'])

        # The tide already held a whole-batch permission but never started before
        # hangup: its first start is rejected.
        status, late = self.stack.start_action('listen', tide_id)
        self.assertEqual(status, 409, late)

        # Both ends reopen against their persistent databases.
        self.stack.restart_gateway()
        self.stack.restart_guide()

        status, batch = self.stack.batch('listen')
        self.assertEqual(status, 200, batch)
        self.assertEqual(batch['status'], 'hung_up')
        self.assertEqual([a['revision_id'] for a in batch['airings']], ['z-boat'])
        self.assertEqual(batch['airings'][0]['gateway_action_id'], boat_id)
        self.assertTrue(batch['closed'])
        self.assertIsNone(batch['window'])

        # Close cannot have sealed before hangup verification; now it seals the
        # root report plus the only actually-started recording.
        status, closed = self.stack.close('end')
        self.assertEqual(status, 200, closed)
        recap_id = closed['recap_id']

        status, recap = self.stack.history(f'recap_id={recap_id}')
        self.assertEqual([a['kind'] for a in recap['airings']], ['menu', 'recording'])
        self.assertEqual([a['revision_id'] for a in recap['airings']], [None, 'z-boat'])
        ferry = recap['airings'][1]
        self.assertEqual(ferry['gateway_action_id'], boat_id)
        self.assertEqual(ferry['origin']['interview_id'], 'boat-source')
        self.assertEqual((ferry['origin']['start_tick'], ferry['origin']['end_tick']), (2, 6))

        status, receipt_view = self.stack.history(f'receipt_id={ferry["receipt_id"]}')
        self.assertEqual(status, 200)
        self.assertEqual(receipt_view['airings'][0]['receipt_id'], ferry['receipt_id'])
        self.assertEqual(receipt_view['airings'][0]['origin']['interview_id'], 'boat-source')

        # Close request replay returns the same recap.
        status, closed_again = self.stack.close('end')
        self.assertEqual(status, 200)
        self.assertEqual(closed_again, closed)

        # First keys after the verified hangup -> 409.
        status, after = self.stack.keys('fresh', 12, '1')
        self.assertEqual(status, 409, after)
        self.assertEqual(after['error'], 'conflict')


class FullBatchAndEmptyBatchTests(GatewayCase):
    def test_complete_127_in_order_with_window_anchor(self):
        _, opened = self.stack.open_call('other')
        status, pending = self.stack.keys('listen', 11, '127', call_id='other')
        self.assertEqual(status, 202, pending)

        status, claim = self.stack.claim('listen', call_id='other')
        self.assertEqual(status, 200)
        boat_id, tide_id = claim['action_ids']

        status, boat = self.stack.start_action('listen', boat_id, call_id='other')
        self.assertEqual(status, 200, boat)
        self.assertEqual(boat['revision_id'], 'z-boat')

        status, poll = self.stack.batch('listen', call_id='other')
        self.assertEqual(status, 202, poll)
        self.assertEqual(poll['status'], 'pending')
        self.assertEqual([a['revision_id'] for a in poll['airings']], ['z-boat'])
        self.assertEqual(poll['airings'][0]['gateway_action_id'], boat_id)

        status, tide = self.stack.start_action('listen', tide_id, call_id='other')
        self.assertEqual(status, 200, tide)
        self.assertEqual(tide['revision_id'], 'a-hall')

        status, done = self.stack.batch('listen', call_id='other')
        self.assertEqual(status, 200, done)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual([a['revision_id'] for a in done['airings']], ['z-boat', 'a-hall'])
        self.assertEqual([a['gateway_action_id'] for a in done['airings']],
                         [boat_id, tide_id])
        self.assertEqual(done['current_menu'], 'root')
        self.assertEqual(done['window']['prefix'], '')
        self.assertEqual(done['window']['deadline'], 15)
        self.assertEqual(done['window']['announcement_id'], done['airings'][1]['receipt_id'])

        # Same bound request replayed returns the original terminal result.
        status, replay = self.stack.keys('listen', 11, '127', call_id='other')
        self.assertEqual(status, 200, replay)
        self.assertEqual(replay['airings'], done['airings'])
        self.assertEqual(replay['window'], done['window'])

        # Close waits for the gateway hangup fact.
        status, closing = self.stack.close('end2', call_id='other')
        self.assertEqual(status, 202, closing)
        self.assertEqual(closing['error'], 'hangup_unverified')
        status, hangup = self.stack.hangup('other')
        self.assertEqual(status, 200, hangup)

        # The completed batch's original result remains reclaimable after hangup.
        status, after_hangup = self.stack.batch('listen', call_id='other')
        self.assertEqual(status, 200, after_hangup)
        self.assertEqual(after_hangup['status'], 'completed')
        self.assertEqual(after_hangup['airings'], done['airings'])

        status, closed = self.stack.close('end2', call_id='other')
        self.assertEqual(status, 200, closed)

        status, recap = self.stack.history(f'recap_id={closed["recap_id"]}', call_id='other')
        self.assertEqual([a['revision_id'] for a in recap['airings']],
                         [None, 'z-boat', 'a-hall'])
        self.assertEqual([a['sequence'] for a in recap['airings']], [1, 2, 3])

    def test_empty_prefix_batch_is_gateway_confirmed(self):
        _, opened = self.stack.open_call('prefixcall')
        status, prefix = self.stack.keys('pref', 11, '1', call_id='prefixcall')
        self.assertEqual(status, 200, prefix)
        self.assertEqual(prefix['status'], 'completed')
        self.assertEqual(prefix['airings'], [])
        self.assertEqual(prefix['window']['prefix'], '1')
        self.assertEqual(prefix['window']['deadline'], 14)
        self.assertEqual(prefix['window']['announcement_id'], opened['announcement_id'])

        status, claim = self.stack.claim('pref', call_id='prefixcall')
        self.assertEqual(status, 200, claim)
        self.assertEqual(claim['policy'], 'whole_batch')
        self.assertEqual(claim['action_ids'], [])

        status, closing = self.stack.close('end3', call_id='prefixcall')
        self.assertEqual(status, 202, closing)
        status, _ = self.stack.hangup('prefixcall')
        self.assertEqual(status, 200)
        status, closed = self.stack.close('end3', call_id='prefixcall')
        self.assertEqual(status, 200, closed)
        status, recap = self.stack.history(f'recap_id={closed["recap_id"]}',
                                           call_id='prefixcall')
        self.assertEqual([a['revision_id'] for a in recap['airings']], [None])

    def test_clock_only_batch_keeps_root_anchor(self):
        _, opened = self.stack.open_call('clock')
        status, prefix = self.stack.keys('prefix', 11, '1', call_id='clock')
        self.assertEqual(status, 200, prefix)
        self.assertEqual(prefix['window']['prefix'], '1')
        self.assertEqual(prefix['window']['deadline'], 14)

        status, advance = self.stack.keys('advance', 13, '', call_id='clock')
        self.assertEqual(status, 200, advance)
        self.assertEqual(advance['status'], 'completed')
        self.assertEqual(advance['airings'], [])
        self.assertEqual(advance['tick'], 13)
        self.assertEqual(advance['window']['prefix'], '1')
        self.assertEqual(advance['window']['deadline'], 14)
        self.assertEqual(advance['window']['announcement_id'], opened['announcement_id'])

    def test_empty_confirmation_after_hangup_is_truncated(self):
        self.stack.open_call('late-hang')
        status, _ = self.stack.hangup('late-hang')
        self.assertEqual(status, 200)

        status, batch = self.stack.keys('pref', 11, '1', call_id='late-hang')
        self.assertEqual(status, 200, batch)
        self.assertEqual(batch['status'], 'hung_up')
        self.assertEqual(batch['airings'], [])
        self.assertTrue(batch['closed'])
        self.assertIsNone(batch['window'])

        status, closed = self.stack.close('end-lh', call_id='late-hang')
        self.assertEqual(status, 200, closed)
        status, recap = self.stack.history(f'recap_id={closed["recap_id"]}',
                                           call_id='late-hang')
        self.assertEqual([a['revision_id'] for a in recap['airings']], [None])


class BusyAndNotFoundTests(GatewayCase):
    def test_competing_keys_point_at_inflight_batch(self):
        self.stack.open_call('busy')
        status, first = self.stack.keys('batch-a', 11, '127', call_id='busy')
        self.assertEqual(status, 202, first)

        status, competing = self.stack.keys('batch-b', 11, '1', call_id='busy')
        self.assertEqual(status, 202, competing)
        self.assertEqual(competing['status'], 'pending')
        self.assertEqual(competing['request_id'], 'batch-a')
        self.assertEqual(competing['batch_request_id'], 'batch-a')

        # The competitor was not bound: a changed argument on the in-flight id conflicts.
        status, conflict = self.stack.keys('batch-a', 12, '127', call_id='busy')
        self.assertEqual(status, 409, conflict)
        self.assertEqual(conflict['error'], 'conflict')

        # Finish the in-flight batch; the earlier competing request can then be
        # processed as a fresh waiting-prefix batch.
        status, claim = self.stack.claim('batch-a', call_id='busy')
        self.assertEqual(status, 200, claim)
        for action_id in claim['action_ids']:
            status, _ = self.stack.start_action('batch-a', action_id, call_id='busy')
            self.assertEqual(status, 200)
        status, finished = self.stack.batch('batch-a', call_id='busy')
        self.assertEqual(status, 200, finished)
        self.assertEqual(finished['status'], 'completed')

        status, later = self.stack.keys('batch-b', 12, '1', call_id='busy')
        self.assertEqual(status, 200, later)
        self.assertEqual(later['status'], 'completed')
        self.assertEqual(later['airings'], [])
        self.assertEqual(later['window']['prefix'], '1')

        status, missing_batch = self.stack.batch('nope', call_id='busy')
        self.assertEqual(status, 404, missing_batch)
        status, missing_call = self.stack.batch('x', call_id='ghost')
        self.assertEqual(status, 404, missing_call)
        status, missing_gw = self.stack.gateway_call('ghost')
        self.assertEqual(status, 404, missing_gw)

    def test_unknown_call_keys_404(self):
        status, result = self.stack.keys('r', 11, '1', call_id='ghost')
        self.assertEqual(status, 404, result)


class DeadlineGatewayRulesTests(GatewayCase):
    def test_deadline_expiry_and_buffered_remainder(self):
        self.stack.open_call('due')
        status, prefix = self.stack.keys('prefix', 11, '1', call_id='due')
        self.assertEqual(status, 200, prefix)
        self.assertEqual(prefix['window']['prefix'], '1')

        status, batch = self.stack.keys('due', 14, '2', call_id='due')
        self.assertEqual(status, 202, batch)
        status, claim = self.stack.claim('due', call_id='due')
        self.assertEqual(status, 200)
        self.assertEqual(len(claim['action_ids']), 2)
        for action_id in claim['action_ids']:
            status, started = self.stack.start_action('due', action_id, call_id='due')
            self.assertEqual(status, 200, started)

        status, done = self.stack.batch('due', call_id='due')
        self.assertEqual(status, 200, done)
        self.assertEqual(done['status'], 'completed', done)
        self.assertEqual([a['revision_id'] for a in done['airings']], ['a-pier', 'm-steps'])
        self.assertEqual([a['tick'] for a in done['airings']], [14, 14])
        self.assertEqual(done['current_menu'], 'root')
        self.assertEqual(done['window']['deadline'], 18)
        self.assertEqual(done['window']['announcement_id'], done['airings'][1]['receipt_id'])


class LostReplyReplayTests(unittest.TestCase):
    def test_dropped_keys_reply_reclaims_progress(self):
        stack = GatewayStack(guide_handler=DroppingGuideHandler)
        stack.__enter__()
        self.addCleanup(stack.__exit__, None, None, None)
        stack.install()
        stack.open_call('lost')

        dropped = stack.keys('lost-batch', 11, '127', call_id='lost',
                             headers={'X-Test-Drop-Reply': '1'})
        self.assertEqual(dropped[0], 'dropped', dropped)

        # Replay with the same request id and parameters after the lost answer.
        status, replay = stack.keys('lost-batch', 11, '127', call_id='lost')
        self.assertEqual(status, 202, replay)
        self.assertEqual(replay['request_id'], 'lost-batch')

        _, claim = stack.claim('lost-batch', call_id='lost')
        for action_id in claim['action_ids']:
            status, _ = stack.start_action('lost-batch', action_id, call_id='lost')
            self.assertEqual(status, 200)
        status, done = stack.batch('lost-batch', call_id='lost')
        self.assertEqual(status, 200, done)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual([a['revision_id'] for a in done['airings']], ['z-boat', 'a-hall'])

        # Changed arguments on the bound request conflict.
        status, changed = stack.keys('lost-batch', 11, '128', call_id='lost')
        self.assertEqual(status, 409, changed)


class GatewayOutageTests(GatewayCase):
    def test_batch_waits_for_gateway_and_recovers(self):
        self.stack.open_call('offline')
        self.stack.stop_gateway()
        status, pending = self.stack.keys('listen', 11, '127', call_id='offline')
        self.assertEqual(status, 202, pending)
        self.assertEqual(pending['status'], 'pending')

        self.stack.restart_gateway()
        status, poll = self.stack.batch('listen', call_id='offline')
        self.assertEqual(status, 202, poll)

        status, claim = self.stack.claim('listen', call_id='offline')
        self.assertEqual(status, 200, claim)
        for action_id in claim['action_ids']:
            status, _ = self.stack.start_action('listen', action_id, call_id='offline')
            self.assertEqual(status, 200)
        status, done = self.stack.batch('listen', call_id='offline')
        self.assertEqual(status, 200, done)
        self.assertEqual(done['status'], 'completed')


class OneAtATimePolicyTests(unittest.TestCase):
    def test_one_at_a_time_releases_next_only_after_start(self):
        stack = GatewayStack(policy='one_at_a_time')
        stack.__enter__()
        self.addCleanup(stack.__exit__, None, None, None)
        stack.install()
        stack.open_call('oa')

        status, pending = stack.keys('listen', 11, '127', call_id='oa')
        self.assertEqual(status, 202, pending)

        status, first_claim = stack.claim('listen', call_id='oa')
        self.assertEqual(status, 200, first_claim)
        self.assertEqual(first_claim['policy'], 'one_at_a_time')
        self.assertEqual(first_claim['action_ids'], ['listen-0'])
        boat_id, tide_id = 'listen-0', 'listen-1'

        # The later action is neither released nor in sequence yet.
        status, too_early = stack.start_action('listen', tide_id, call_id='oa')
        self.assertEqual(status, 409, too_early)

        status, boat = stack.start_action('listen', boat_id, call_id='oa')
        self.assertEqual(status, 200, boat)
        self.assertEqual(boat['revision_id'], 'z-boat')

        status, second_claim = stack.claim('listen', call_id='oa')
        self.assertEqual(status, 200, second_claim)
        self.assertEqual(second_claim['action_ids'], [tide_id])

        # The guide end stops; the already-released next action still starts.
        stack.stop_guide()
        status, tide = stack.start_action('listen', tide_id, call_id='oa')
        self.assertEqual(status, 200, tide)
        self.assertEqual(tide['revision_id'], 'a-hall')

        stack.restart_guide()
        status, done = stack.batch('listen', call_id='oa')
        self.assertEqual(status, 200, done)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual([a['revision_id'] for a in done['airings']], ['z-boat', 'a-hall'])
        self.assertEqual(done['window']['deadline'], 15)


class GatewayBusinessStateMachineTests(GatewayCase):
    def test_claim_start_hangup_rules_and_persistence(self):
        # Direct registration of a two-action batch (menu then recording).
        status, claim = self.stack.gw.request(
            'POST', '/gateway/calls/direct/batches/b1/claim',
            {'actions': [{'kind': 'menu', 'revision_id': None},
                         {'kind': 'recording', 'revision_id': 'z-boat'}]})
        self.assertEqual(status, 200, claim)
        self.assertEqual(claim['policy'], 'whole_batch')
        menu_id, recording_id = claim['action_ids']
        self.assertEqual(menu_id, 'b1-a0')
        self.assertEqual(recording_id, 'b1-a1')

        status, out_of_order = self.stack.start_action('b1', recording_id, call_id='direct')
        self.assertEqual(status, 409, out_of_order)

        status, menu_start = self.stack.start_action('b1', menu_id, call_id='direct')
        self.assertEqual(status, 200, menu_start)
        self.assertEqual(menu_start['kind'], 'menu')
        self.assertIsNone(menu_start['revision_id'])
        event_id = menu_start['event_id']

        status, menu_replay = self.stack.start_action('b1', menu_id, call_id='direct')
        self.assertEqual(status, 200)
        self.assertEqual(menu_replay['event_id'], event_id)

        status, recording_start = self.stack.start_action('b1', recording_id, call_id='direct')
        self.assertEqual(status, 200)
        self.assertEqual(recording_start['revision_id'], 'z-boat')

        # Known action mixed into another batch is a cross-batch conflict.
        status, cross_register = self.stack.gw.request(
            'POST', '/gateway/calls/direct/batches/b2/claim',
            {'actions': [{'action_id': menu_id, 'kind': 'menu', 'revision_id': None}]})
        self.assertEqual(status, 409, cross_register)
        status, cross_start = self.stack.start_action('b2', menu_id, call_id='direct')
        self.assertEqual(status, 409, cross_start)

        # Hangup is idempotent and orders after the starts in event ids.
        status, hangup = self.stack.hangup('direct')
        self.assertEqual(status, 200)
        hangup_event = hangup['event_id']
        status, hangup_again = self.stack.hangup('direct')
        self.assertEqual(status, 200)
        self.assertEqual(hangup_again['event_id'], hangup_event)

        # A freshly claimed action after hangup cannot have its first start.
        status, claim3 = self.stack.claim('b3', call_id='direct',
                                           payload={'actions': [
                                               {'kind': 'recording', 'revision_id': 'a-hall'}]})
        self.assertEqual(status, 200, claim3)
        fresh_id = claim3['action_ids'][0]
        status, blocked = self.stack.start_action('b3', fresh_id, call_id='direct')
        self.assertEqual(status, 409, blocked)

        status, view = self.stack.gateway_call('direct')
        self.assertEqual(status, 200)
        self.assertEqual([a['action_id'] for a in view['airings']], [menu_id, recording_id])
        self.assertGreater(view['hangup']['event_id'], view['airings'][-1]['event_id'])

        status, unknown = self.stack.gateway_call('never')
        self.assertEqual(status, 404, unknown)

        # A legal empty batch confirms with an empty action array.
        status, empty_claim = self.stack.claim('empty', call_id='empty-call')
        self.assertEqual(status, 200, empty_claim)
        self.assertEqual(empty_claim['action_ids'], [])

    def test_gateway_restart_reads_facts_back(self):
        self.stack.open_call('persist')
        status, _ = self.stack.keys('listen', 11, '127', call_id='persist')
        self.assertEqual(status, 202)
        status, claim = self.stack.claim('listen', call_id='persist')
        boat_id, tide_id = claim['action_ids']
        status, boat = self.stack.start_action('listen', boat_id, call_id='persist')
        self.assertEqual(status, 200)
        boat_event = boat['event_id']

        self.stack.restart_gateway()
        status, view = self.stack.gateway_call('persist')
        self.assertEqual(status, 200)
        self.assertEqual([a['action_id'] for a in view['airings']], [boat_id])
        self.assertEqual(view['airings'][0]['event_id'], boat_event)

        status, replay = self.stack.start_action('listen', boat_id, call_id='persist')
        self.assertEqual(status, 200)
        self.assertEqual(replay['event_id'], boat_event)

        status, poll = self.stack.batch('listen', call_id='persist')
        self.assertEqual(status, 202, poll)
        self.assertEqual([a['revision_id'] for a in poll['airings']], ['z-boat'])

        status, _ = self.stack.start_action('listen', tide_id, call_id='persist')
        self.assertEqual(status, 200)
        status, done = self.stack.batch('listen', call_id='persist')
        self.assertEqual(status, 200, done)
        self.assertEqual(done['status'], 'completed')
        self.assertEqual([a['revision_id'] for a in done['airings']], ['z-boat', 'a-hall'])


if __name__ == '__main__':
    unittest.main()
