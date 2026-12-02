"""Pure planning for a gateway keys batch.

The gateway path must validate the whole request against the frozen edition before
any permission is claimed, and must describe every airing the ordinary path would
produce.  This module mirrors ``keypad.digits.submit_keys`` one decision at a time
but only reads edition/recording facts and returns descriptor steps; receipts are
created later, when the gateway reports each action's actual start.
"""
from dataclasses import dataclass, field

from airing.playout import menu_airing_data, selection_airing_data
from edition.releases import load_edition_menu
from keypad.expiry import resolve_expiry
from keypad.matching import match_digit
from keypad.remainder import DigitCursor
from keypad.windows import PendingDigitWindow


@dataclass(frozen=True)
class PlannedStep:
    tick: int
    kind: str
    source_menu: str
    announced_menu: str
    prompt: str
    key: str | None
    revision_id: str | None
    recording_title: str | None
    recording_ticks: int | None

    def descriptor(self) -> dict:
        """Metadata handed to the gateway when the batch is registered."""
        return {
            'kind': self.kind,
            'revision_id': self.revision_id,
            'key': self.key,
            'source_menu': self.source_menu,
            'announced_menu': self.announced_menu,
            'prompt': self.prompt,
            'recording_title': self.recording_title,
            'recording_ticks': self.recording_ticks,
            'tick': self.tick,
        }

    def receipt_kwargs(self) -> dict:
        return {
            'tick': self.tick,
            'kind': self.kind,
            'source_menu': self.source_menu,
            'announced_menu': self.announced_menu,
            'prompt': self.prompt,
            'key': self.key,
            'revision_id': self.revision_id,
            'recording_title': self.recording_title,
            'recording_ticks': self.recording_ticks,
        }


@dataclass
class KeyPlan:
    steps: list[PlannedStep] = field(default_factory=list)
    final_prefix: str = ''


def plan_key_steps(db, call, window: PendingDigitWindow, tick: int, digits: str) -> KeyPlan:
    routes, _ = load_edition_menu(db, call.edition_id, call.current_menu)
    cursor = DigitCursor(digits)
    plan = KeyPlan()
    prefix = window.prefix
    current_menu = call.current_menu

    # Only the window present on entry can expire in this request.
    expiry = resolve_expiry(window, routes, tick)
    if expiry.kind != 'pending':
        if expiry.kind == 'selection':
            data = selection_airing_data(db, call.call_id, call.edition_id,
                                          current_menu, expiry.key, tick)
            cursor.prepend(expiry.remainder)
        else:
            data = menu_airing_data(db, call.call_id, call.edition_id, current_menu, tick)
        plan.steps.append(PlannedStep(**data))
        current_menu = data['announced_menu']
        routes, _ = load_edition_menu(db, call.edition_id, current_menu)
        prefix = ''

    while cursor.has_next():
        digit = cursor.take()
        decision = match_digit(routes, prefix, digit)
        if decision.kind == 'waiting':
            prefix = decision.prefix
            continue
        if decision.kind == 'invalid':
            raise ValueError(
                f'digits {prefix + digit!r} have no route in menu {routes.menu_id!r}')

        data = selection_airing_data(db, call.call_id, call.edition_id,
                                     current_menu, decision.key, tick)
        plan.steps.append(PlannedStep(**data))
        current_menu = data['announced_menu']
        routes, _ = load_edition_menu(db, call.edition_id, current_menu)
        prefix = ''
        cursor.prepend(decision.remainder)

    plan.final_prefix = prefix
    return plan
