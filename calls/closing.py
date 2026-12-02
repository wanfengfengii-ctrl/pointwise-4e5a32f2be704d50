from airing.recap import seal_recap
from airing.receipts import find_request_result, store_request_result
from calls.gateway_batches import gateway_hangup_seen, reconcile_all_pending
from calls.menu import load_call
from keypad.windows import discard_window


def seal_close_result(db, call_id: str, request_id: str, arguments: dict) -> dict:
    call = load_call(db, call_id)
    if not call.closed:
        db.execute('UPDATE live_calls SET closed = 1 WHERE call_id = ?', (call_id,))
        discard_window(db, call_id)
    recap = seal_recap(db, call_id)
    result = {'call_id': call_id, 'recap_id': recap.recap_id}
    store_request_result(db, 'close', '', request_id, arguments, result)
    return result


def close_call(db, call_id: str, request_id: str, gateway_url: str | None = None):
    arguments = {'call_id': call_id}
    prior = find_request_result(db, 'close', '', request_id, arguments)
    if prior is not None:
        return 200, prior
    call = load_call(db, call_id)

    if call.mode == 'gateway':
        # Pull every unsettled batch's facts first (this may truncate a batch at
        # the actually-started prefix), then require the gateway's hangup fact.
        reconcile_all_pending(db, gateway_url or '', call_id)
        if not gateway_hangup_seen(gateway_url or '', call_id):
            return 202, {
                'status': 'pending',
                'error': 'hangup_unverified',
                'detail': 'the gateway has not confirmed that the call is hung up',
            }
        return 200, seal_close_result(db, call_id, request_id, arguments)

    return 200, seal_close_result(db, call_id, request_id, arguments)
