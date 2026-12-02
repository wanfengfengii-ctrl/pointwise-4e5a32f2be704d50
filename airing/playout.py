from airing.receipts import AiringReceipt, append_receipt
from edition.releases import load_edition_menu
from edition.routes import route_for_key
from recordings.revisions import load_recording_revision


def menu_airing_data(db, call_id: str, edition_id: str, menu_id: str, tick: int) -> dict:
    _, prompt = load_edition_menu(db, edition_id, menu_id)
    return {
        'tick': tick,
        'kind': 'menu',
        'source_menu': menu_id,
        'announced_menu': prompt.menu_id,
        'prompt': prompt.text,
        'key': None,
        'revision_id': None,
        'recording_title': None,
        'recording_ticks': None,
    }


def selection_airing_data(db, call_id: str, edition_id: str, menu_id: str, key: str,
                          tick: int) -> dict:
    routes, _ = load_edition_menu(db, edition_id, menu_id)
    entry = route_for_key(routes, key)
    recording = load_recording_revision(db, entry.revision_id)
    _, prompt = load_edition_menu(db, edition_id, entry.next_menu)
    return {
        'tick': tick,
        'kind': 'recording',
        'source_menu': menu_id,
        'announced_menu': prompt.menu_id,
        'prompt': prompt.text,
        'key': key,
        'revision_id': recording.revision_id,
        'recording_title': recording.title,
        'recording_ticks': recording.ticks,
    }


def play_menu(db, call_id: str, edition_id: str, menu_id: str, tick: int,
              gateway_action_id: str | None = None) -> AiringReceipt:
    data = menu_airing_data(db, call_id, edition_id, menu_id, tick)
    return append_receipt(db, call_id=call_id, edition_id=edition_id,
                          gateway_action_id=gateway_action_id, **data)


def play_selection(db, call_id: str, edition_id: str, menu_id: str, key: str,
                   tick: int, gateway_action_id: str | None = None) -> AiringReceipt:
    data = selection_airing_data(db, call_id, edition_id, menu_id, key, tick)
    return append_receipt(db, call_id=call_id, edition_id=edition_id,
                          gateway_action_id=gateway_action_id, **data)
