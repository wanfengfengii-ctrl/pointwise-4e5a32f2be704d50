"""Gateway business orchestration: batch permission claims, action starts and
hangup records, all persisted in the gateway's own SQLite database alongside the
raw ``device_facts`` journal from ``gateway_fixture``.

Contract (see GATEWAY.md):

* ``claim`` with ``{}`` announces the fixed release ``policy`` and the action ids
  currently claimable for the batch.  The guide registers the planned descriptors
  with an optional ``actions`` list on its internal claim; a bare re-claim then
  reports the same slots and current eligibility.
* ``start`` records the actual start fact for one action and returns its original
  execution record (``action_id``, ``event_id``, ``kind``, ``revision_id``).
  Reposting a successful action returns the same original record; changed content
  conflicts.  Out-of-order, ineligible, cross-batch or first-start-after-hangup
  requests are 409; unknown call/batch/action is 404.
* ``hangup`` is idempotent per call and returns the original hangup record.
* ``GET`` returns all start records (``airings``) in event order and the current
  ``hangup`` record (null until hangup).
"""
import json
import sqlite3

from calls.http import HTTPProblem
from gateway_facts import record_fact, read_facts


POLICIES = ('whole_batch', 'one_at_a_time')
HANGUP_ACTION_ID = 'hangup'


def create_gateway_schema(db: sqlite3.Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS gw_calls (
            call_id TEXT PRIMARY KEY NOT NULL,
            policy TEXT NOT NULL
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS gw_batches (
            call_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            policy TEXT NOT NULL,
            PRIMARY KEY (call_id, request_id)
        )
    ''')
    db.execute('''
        CREATE TABLE IF NOT EXISTS gw_actions (
            action_id TEXT NOT NULL,
            call_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            position INTEGER NOT NULL,
            descriptor TEXT NOT NULL,
            granted INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (call_id, action_id),
            UNIQUE (call_id, request_id, position)
        )
    ''')


def _encode(document: dict) -> str:
    return json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _load_call_row(db, call_id: str):
    return db.execute('SELECT * FROM gw_calls WHERE call_id = ?', (call_id,)).fetchone()


def _ensure_call(db, call_id: str, policy: str):
    row = _load_call_row(db, call_id)
    if row is None:
        db.execute('INSERT INTO gw_calls (call_id, policy) VALUES (?, ?)', (call_id, policy))
        return policy
    return row['policy']


def _load_batch(db, call_id: str, request_id: str):
    return db.execute(
        'SELECT * FROM gw_batches WHERE call_id = ? AND request_id = ?',
        (call_id, request_id)).fetchone()


def _load_action(db, call_id: str, action_id: str):
    return db.execute(
        'SELECT * FROM gw_actions WHERE call_id = ? AND action_id = ?',
        (call_id, action_id)).fetchone()


def _batch_actions(db, call_id: str, request_id: str):
    rows = db.execute('''
        SELECT * FROM gw_actions WHERE call_id = ? AND request_id = ?
        ORDER BY position
    ''', (call_id, request_id)).fetchall()
    return [dict(row) for row in rows]


def _start_fact_map(db, call_id: str) -> dict[str, dict]:
    facts = read_facts(db, call_id)
    return {fact['action_id']: fact for fact in facts if fact['kind'] == 'start'}


def _hangup_fact(db, call_id: str):
    facts = read_facts(db, call_id)
    hangups = [fact for fact in facts if fact['kind'] == 'hangup']
    return hangups[-1] if hangups else None


def _execution_view(fact: dict) -> dict:
    value = fact.get('value') if isinstance(fact.get('value'), dict) else {}
    view = dict(value)
    view['action_id'] = fact['action_id']
    view['event_id'] = fact['event_id']
    view.setdefault('kind', None)
    view.setdefault('revision_id', None)
    return view


def _register_actions(db, call_id: str, request_id: str, actions: list, policy: str) -> list[dict]:
    """Insert plan slots from the guide's registration. Idempotent for the same plan."""
    existing = _batch_actions(db, call_id, request_id)
    if existing:
        registered = [json.loads(row['descriptor']) for row in existing]
        if actions is not None:
            incoming = []
            for item in actions:
                if not isinstance(item, dict):
                    raise ValueError('each registered action must be an object')
                doc = _descriptor_doc(item)
                doc.pop('action_id', None)
                incoming.append(doc)
            if len(actions) != len(registered) or any(
                    _encode(incoming_item) != _encode(stored)
                    for incoming_item, stored in zip(incoming, registered)):
                raise HTTPProblem(409, 'conflict',
                                  'batch was already registered with different actions')
        return existing
    if actions is None:
        return []
    slots = []
    for position, item in enumerate(actions):
        if not isinstance(item, dict):
            raise ValueError('each registered action must be an object')
        descriptor = _descriptor_doc(item)
        action_id = descriptor.pop('action_id', None) or f'{request_id}-a{position}'
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError('action_id must be a nonempty string')
        clash = _load_action(db, call_id, action_id)
        if clash is not None and clash['request_id'] != request_id:
            raise HTTPProblem(409, 'conflict',
                              f'action {action_id!r} belongs to another batch')
        db.execute('''
            INSERT INTO gw_actions (action_id, call_id, request_id, position, descriptor, granted)
            VALUES (?, ?, ?, ?, ?, 0)
        ''', (action_id, call_id, request_id, position, _encode(descriptor)))
        slots.append({'action_id': action_id, 'call_id': call_id,
                      'request_id': request_id, 'position': position,
                      'descriptor': _encode(descriptor), 'granted': 0})
    return slots


def _descriptor_doc(item: dict) -> dict:
    allowed = ('kind', 'revision_id', 'key', 'source_menu', 'announced_menu', 'prompt',
               'recording_title', 'recording_ticks', 'tick', 'request_id')
    doc = {key: item[key] for key in allowed if key in item}
    if 'action_id' in item:
        doc['action_id'] = item['action_id']
    return doc


def claim_batch(db, call_id: str, request_id: str, payload: dict, policy: str) -> tuple[int, dict]:
    if not isinstance(call_id, str) or not call_id.strip():
        raise ValueError('call id must be a nonempty string')
    if not isinstance(request_id, str) or not request_id.strip():
        raise ValueError('request id must be a nonempty string')
    if policy not in POLICIES:
        raise ValueError(f'unknown gateway policy: {policy!r}')
    if not isinstance(payload, dict):
        raise ValueError('claim body must be a JSON object')
    actions = payload.get('actions')
    if actions is not None and not isinstance(actions, list):
        raise ValueError('actions must be an array of descriptors')

    effective_policy = _ensure_call(db, call_id, policy)
    batch = _load_batch(db, call_id, request_id)
    if batch is None:
        db.execute('INSERT INTO gw_batches (call_id, request_id, policy) VALUES (?, ?, ?)',
                   (call_id, request_id, effective_policy))
    elif batch['policy'] != effective_policy:
        # The museum gateway has one fixed policy; a persisted batch keeps its own
        # recorded policy but eligibility follows the running gateway policy.
        pass

    slots = _register_actions(db, call_id, request_id, actions, effective_policy)
    started = _start_fact_map(db, call_id)
    hangup = _hangup_fact(db, call_id)
    hung_up = hangup is not None

    if effective_policy == 'whole_batch':
        claimable = []
        for slot in slots:
            db.execute('UPDATE gw_actions SET granted = 1 WHERE action_id = ?',
                       (slot['action_id'],))
            claimable.append(slot['action_id'])
        body = {
            'policy': effective_policy,
            'action_ids': claimable,
            'hangup': _execution_view(hangup) if hung_up else None,
        }
        return 200, body

    # one_at_a_time: expose the first slot without a start fact.  Re-claiming
    # while that frontier is already granted returns the same id (viewing current
    # eligibility); the start endpoint still enforces the sequence.
    frontier = None
    for slot in slots:
        if slot['action_id'] not in started:
            frontier = slot
            break
    if frontier is None:
        return 200, {'policy': effective_policy, 'action_ids': [],
                     'hangup': _execution_view(hangup) if hung_up else None}
    db.execute('UPDATE gw_actions SET granted = 1 WHERE action_id = ?',
               (frontier['action_id'],))
    return 200, {'policy': effective_policy, 'action_ids': [frontier['action_id']],
                 'pending_action_id': frontier['action_id'],
                 'hangup': _execution_view(hangup) if hung_up else None}


def start_action(db, call_id: str, request_id: str, payload: dict) -> tuple[int, dict]:
    if not isinstance(payload, dict):
        raise ValueError('start body must be a JSON object')
    action_id = payload.get('action_id')
    if not isinstance(action_id, str) or not action_id.strip():
        raise ValueError('action_id must be a nonempty string')

    # Resolve the action within this call first so a known action mixed into
    # another batch is reported as a cross-batch conflict even if the addressed
    # batch was never registered.
    slot = _load_action(db, call_id, action_id)
    if slot is not None and slot['request_id'] != request_id:
        raise HTTPProblem(409, 'conflict',
                          f'action {action_id!r} is bound to another batch')

    batch = _load_batch(db, call_id, request_id)
    if batch is None:
        if slot is None:
            raise KeyError(request_id)
        raise HTTPProblem(409, 'conflict',
                          f'batch {request_id!r} is not registered for this call')

    if slot is None:
        raise KeyError(action_id)

    started = _start_fact_map(db, call_id)
    prior = started.get(action_id)
    if prior is not None:
        # A successful action is replayed to its original execution record.  The
        # fact journal itself rejects changed content with 409.
        return 200, _execution_view(prior)

    hangup = _hangup_fact(db, call_id)
    if hangup is not None:
        raise HTTPProblem(409, 'conflict',
                          'call has hung up; an in-flight permission cannot start first')

    slots = _batch_actions(db, call_id, request_id)
    position = slot['position']
    for earlier in slots[:position]:
        if earlier['action_id'] not in started:
            raise HTTPProblem(409, 'conflict',
                              f'action {action_id!r} is out of sequence')
    if not slot['granted']:
        raise HTTPProblem(409, 'conflict',
                          f'action {action_id!r} has no claim permission')
    if batch['policy'] == 'one_at_a_time':
        first_unstarted = next((item for item in slots if item['action_id'] not in started),
                               None)
        if first_unstarted is None or first_unstarted['action_id'] != action_id:
            raise HTTPProblem(409, 'conflict',
                              f'action {action_id!r} is not the released next action')

    descriptor = json.loads(slot['descriptor'])
    # The start body may refine the recorded descriptor; the registered plan is
    # authoritative for the broadcast identity, but extra caller fields are kept.
    for key in ('kind', 'revision_id', 'key', 'prompt', 'recording_title',
                'recording_ticks', 'tick'):
        if key in payload and payload[key] is not None:
            descriptor[key] = payload[key]
    descriptor['action_id'] = action_id
    descriptor.setdefault('request_id', request_id)
    kind = descriptor.get('kind')
    if kind is not None and kind not in ('menu', 'recording'):
        raise ValueError("kind must be 'menu' or 'recording'")

    fact = record_fact(db, call_id, action_id, 'start', descriptor)
    db.execute('UPDATE gw_actions SET granted = 1 WHERE action_id = ?', (action_id,))
    return 200, _execution_view(fact)


def hangup_call(db, call_id: str, policy: str = 'whole_batch') -> tuple[int, dict]:
    if not isinstance(call_id, str) or not call_id.strip():
        raise ValueError('call id must be a nonempty string')
    _ensure_call(db, call_id, policy)
    fact = record_fact(db, call_id, HANGUP_ACTION_ID, 'hangup', {})
    return 200, {'action_id': HANGUP_ACTION_ID, 'event_id': fact['event_id'],
                 'kind': 'hangup'}


def get_gateway_call(db, call_id: str) -> dict:
    call_row = _load_call_row(db, call_id)
    facts = read_facts(db, call_id)
    if call_row is None and not facts:
        raise KeyError(call_id)
    airings = [_execution_view(fact) for fact in facts if fact['kind'] == 'start']
    hangup_fact = _hangup_fact(db, call_id)
    hangup = None if hangup_fact is None else {
        'action_id': hangup_fact['action_id'],
        'event_id': hangup_fact['event_id'],
        **(hangup_fact['value'] if isinstance(hangup_fact['value'], dict) else {}),
    }
    return {
        'call_id': call_id,
        'policy': call_row['policy'] if call_row is not None else None,
        'airings': airings,
        'hangup': hangup,
    }
