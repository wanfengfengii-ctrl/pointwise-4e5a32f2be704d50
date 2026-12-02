"""Guide-side gateway batch lifecycle.

A gateway keys request is validated and planned against the frozen edition as a
whole, then bound to ``(call_id, request_id)`` in the guide's own database.  The
batch stays ``pending`` while the gateway has not reported every planned action's
actual start (or the call's hangup).  Facts are reconciled by querying the
gateway; each observed contiguous start prefix becomes the guide's original
airing receipt linked by ``gateway_action_id``.  Only when the whole batch is
verified does the continuation window advance.  A hangup before outstanding
airings truncates the batch to the actually-started contiguous prefix.
"""
from dataclasses import asdict
import json
import sqlite3

from airing.receipts import RequestConflict, append_receipt, load_receipt
from calls.gateway_client import GatewayClient, GatewayUnavailable, gateway_base_url
from calls.menu import LiveCall, load_call, set_announced_menu
from keypad.gateway_plan import plan_key_steps
from keypad.windows import (call_state, discard_window, load_window,
                            save_prefix, start_window)


STATUS_PENDING = 'pending'
STATUS_COMPLETED = 'completed'
STATUS_HUNG_UP = 'hung_up'


def create_gateway_batch_schema(db: sqlite3.Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS gateway_batches (
            call_id TEXT NOT NULL REFERENCES live_calls(call_id),
            request_id TEXT NOT NULL,
            arguments TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending', 'completed', 'hung_up')),
            plan TEXT NOT NULL,
            final_prefix TEXT NOT NULL DEFAULT '',
            policy TEXT,
            terminal_result TEXT,
            PRIMARY KEY (call_id, request_id)
        )
    ''')


def _encode(document: dict) -> str:
    return json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False)


def _load_row(db, call_id: str, request_id: str):
    return db.execute(
        'SELECT * FROM gateway_batches WHERE call_id = ? AND request_id = ?',
        (call_id, request_id)).fetchone()


def _pending_row(db, call_id: str):
    return db.execute('''
        SELECT * FROM gateway_batches WHERE call_id = ? AND status = 'pending'
        ORDER BY rowid LIMIT 1
    ''', (call_id,)).fetchone()


def list_batch_rows(db, call_id: str):
    return db.execute(
        'SELECT * FROM gateway_batches WHERE call_id = ? ORDER BY rowid',
        (call_id,)).fetchall()


def _plan(row) -> list[dict]:
    return json.loads(row['plan'])


def _persist_plan(db, row, plan: list[dict]) -> None:
    db.execute('UPDATE gateway_batches SET plan = ? WHERE call_id = ? AND request_id = ?',
               (_encode(plan), row['call_id'], row['request_id']))


def _airing_dicts(db, plan: list[dict]) -> list[dict]:
    airings = []
    for step in plan:
        receipt_id = step.get('receipt_id')
        if receipt_id is None:
            continue
        airings.append(asdict(load_receipt(db, receipt_id)))
    return airings


def _pending_body(db, row) -> dict:
    plan = _plan(row)
    call = load_call(db, row['call_id'])
    window = load_window(db, row['call_id'])
    return {
        **call_state(call, window),
        'request_id': row['request_id'],
        'status': STATUS_PENDING,
        'airings': _airing_dicts(db, plan),
    }


def _terminal_body(row) -> dict:
    return json.loads(row['terminal_result'])


def _respond(db, row) -> tuple[int, dict]:
    if row['status'] == STATUS_PENDING:
        return 202, _pending_body(db, row)
    return 200, _terminal_body(row)


def _client(base_url: str) -> GatewayClient:
    return GatewayClient(base_url or gateway_base_url())


def _register_and_fetch(client: GatewayClient, row) -> dict | None:
    """Claim/refresh the batch permission and fetch gateway facts.

    Returns the gateway call document, or None when the gateway is unreachable.
    """
    plan = _plan(row)
    descriptors = [{key: value for key, value in step.items()
                    if key not in ('receipt_id',)} for step in plan]
    try:
        client.claim(row['call_id'], row['request_id'], actions=descriptors)
    except GatewayUnavailable:
        pass
    try:
        status, document = client.get_call(row['call_id'])
    except GatewayUnavailable:
        return None
    if status != 200 or not isinstance(document, dict):
        return None
    return document


def reconcile_batch(db, base_url: str, row) -> object:
    """Pull gateway facts into local receipts and terminalize the batch.

    Safe to call repeatedly; never starts a gateway action itself.
    """
    if row['status'] != STATUS_PENDING:
        # A terminal batch's original result is always reclaimed as stored; later
        # gateway events (e.g. hangup after the last start) must not rewrite it.
        return row
    client = _client(base_url)
    gateway = _register_and_fetch(client, row)
    if gateway is None:
        return row

    policy = gateway.get('policy')
    if policy and policy != row['policy']:
        db.execute('UPDATE gateway_batches SET policy = ? WHERE call_id = ? AND request_id = ?',
                   (policy, row['call_id'], row['request_id']))
        row = _load_row(db, row['call_id'], row['request_id'])

    started = {item.get('action_id'): item
               for item in gateway.get('airings', []) if isinstance(item, dict)}
    hangup = gateway.get('hangup') if isinstance(gateway.get('hangup'), dict) else None
    plan = _plan(row)

    prefix_len = 0
    for step in plan:
        action_id = step.get('action_id')
        if not action_id or action_id not in started:
            break
        prefix_len += 1
        if step.get('receipt_id') is None:
            receipt = append_receipt(
                db,
                call_id=row['call_id'],
                edition_id=load_call(db, row['call_id']).edition_id,
                tick=step['tick'],
                kind=step['kind'],
                source_menu=step['source_menu'],
                announced_menu=step['announced_menu'],
                prompt=step['prompt'],
                key=step.get('key'),
                revision_id=step.get('revision_id'),
                recording_title=step.get('recording_title'),
                recording_ticks=step.get('recording_ticks'),
                gateway_action_id=action_id,
            )
            step['receipt_id'] = receipt.receipt_id
    _persist_plan(db, row, plan)
    row = _load_row(db, row['call_id'], row['request_id'])
    plan = _plan(row)

    truncated = hangup is not None and (prefix_len < len(plan) or len(plan) == 0)
    if truncated:
        # The call is over: truncate to the started contiguous prefix (an empty
        # confirmation batch has an empty prefix) and close the local call/window
        # before materializing the terminal batch body.
        db.execute('UPDATE live_calls SET closed = 1 WHERE call_id = ?', (row['call_id'],))
        discard_window(db, row['call_id'])
        body = _build_hung_up_body(db, row, plan, prefix_len)
        db.execute('''
            UPDATE gateway_batches SET status = ?, terminal_result = ?
            WHERE call_id = ? AND request_id = ?
        ''', (STATUS_HUNG_UP, _encode(body), row['call_id'], row['request_id']))
        return _load_row(db, row['call_id'], row['request_id'])

    if prefix_len == len(plan):
        body = _build_completed_body(db, row, plan)
        db.execute('''
            UPDATE gateway_batches SET status = ?, terminal_result = ?
            WHERE call_id = ? AND request_id = ?
        ''', (STATUS_COMPLETED, _encode(body), row['call_id'], row['request_id']))
        if hangup is not None:
            # Every planned broadcast had actually started; the batch result keeps
            # its terminal window, while the verified hangup closes the call.
            db.execute('UPDATE live_calls SET closed = 1 WHERE call_id = ?',
                       (row['call_id'],))
            discard_window(db, row['call_id'])
        return _load_row(db, row['call_id'], row['request_id'])

    return row


def _advance_window(db, call_id: str, plan: list[dict], final_prefix: str):
    call = load_call(db, call_id)
    window = load_window(db, call_id)
    for step in plan:
        receipt = load_receipt(db, step['receipt_id'])
        call = set_announced_menu(db, call, receipt.receipt_id)
        window = start_window(db, call, receipt)
    if plan:
        if final_prefix != window.prefix:
            window = save_prefix(db, window, final_prefix)
    else:
        if window is not None and final_prefix != window.prefix:
            window = save_prefix(db, window, final_prefix)
    return call, window


def _build_completed_body(db, row, plan: list[dict]) -> dict:
    final_prefix = row['final_prefix']
    call, window = _advance_window(db, row['call_id'], plan, final_prefix)
    airings = [asdict(load_receipt(db, step['receipt_id'])) for step in plan]
    return {**call_state(call, window),
            'request_id': row['request_id'],
            'status': STATUS_COMPLETED,
            'airings': airings}


def _build_hung_up_body(db, row, plan: list[dict], prefix_len: int) -> dict:
    call = load_call(db, row['call_id'])
    airings = [asdict(load_receipt(db, plan[i]['receipt_id'])) for i in range(prefix_len)]
    return {**call_state(call, None),
            'request_id': row['request_id'],
            'status': STATUS_HUNG_UP,
            'airings': airings}


def submit_gateway_keys(db, base_url: str, call: LiveCall, request_id: str,
                        tick: int, digits: str) -> tuple[int, dict]:
    if not isinstance(request_id, str) or not request_id.strip():
        raise ValueError('request_id must be a nonempty string')
    arguments = {'tick': tick, 'digits': digits}
    encoded_arguments = _encode(arguments)

    existing = _load_row(db, call.call_id, request_id)
    if existing is not None:
        if existing['arguments'] != encoded_arguments:
            raise RequestConflict('request_id was committed with different arguments')
        existing = reconcile_batch(db, base_url, existing)
        return _respond(db, existing)

    if call.closed:
        raise RequestConflict('call is closed')

    busy = _pending_row(db, call.call_id)
    if busy is not None:
        # Each call runs at most one unsettled batch; point the competitor at it.
        body = _pending_body(db, busy)
        body['batch_request_id'] = busy['request_id']
        body['error'] = 'batch_in_progress'
        body['detail'] = 'this call already has an unsettled keys batch'
        return 202, body

    from keypad.digits import validate_digits
    validate_digits(digits)
    from calls.timing import advance_clock, validate_tick
    validate_tick(tick)
    window = load_window(db, call.call_id)
    if window is None or window.announcement_id != call.announcement_id:
        raise ValueError('the call has no window for its current announcement')
    call = advance_clock(db, call, tick)

    plan = plan_key_steps(db, call, window, tick, digits)
    steps = []
    for position, step in enumerate(plan.steps):
        doc = step.descriptor()
        doc['action_id'] = f'{request_id}-{position}'
        doc['receipt_id'] = None
        steps.append(doc)

    db.execute('''
        INSERT INTO gateway_batches
            (call_id, request_id, arguments, status, plan, final_prefix, policy, terminal_result)
        VALUES (?, ?, ?, 'pending', ?, ?, NULL, NULL)
    ''', (call.call_id, request_id, encoded_arguments, _encode(steps), plan.final_prefix))
    row = _load_row(db, call.call_id, request_id)
    row = reconcile_batch(db, base_url, row)
    return _respond(db, row)


def get_gateway_batch(db, base_url: str, call_id: str,
                      request_id: str) -> tuple[int, dict]:
    row = _load_row(db, call_id, request_id)
    if row is None:
        raise KeyError(request_id)
    row = reconcile_batch(db, base_url, row)
    return _respond(db, row)


def reconcile_all_pending(db, base_url: str, call_id: str) -> None:
    for row in list_batch_rows(db, call_id):
        if row['status'] == STATUS_PENDING:
            reconcile_batch(db, base_url, row)


def gateway_hangup_seen(base_url: str, call_id: str) -> bool:
    client = _client(base_url)
    try:
        status, document = client.get_call(call_id)
    except GatewayUnavailable:
        return False
    if status != 200 or not isinstance(document, dict):
        return False
    return isinstance(document.get('hangup'), dict)
