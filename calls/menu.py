from dataclasses import dataclass
import sqlite3

from airing.receipts import RequestConflict, load_receipt


@dataclass(frozen=True)
class LiveCall:
    call_id: str
    edition_id: str
    tick: int
    current_menu: str | None
    announcement_id: int | None
    closed: bool
    mode: str = 'ordinary'


def create_call_schema(db: sqlite3.Connection) -> None:
    db.execute('''
        CREATE TABLE IF NOT EXISTS live_calls (
            call_id TEXT PRIMARY KEY NOT NULL,
            edition_id TEXT NOT NULL REFERENCES editions(edition_id),
            tick INTEGER NOT NULL,
            current_menu TEXT,
            announcement_id INTEGER REFERENCES airing_receipts(receipt_id),
            closed INTEGER NOT NULL DEFAULT 0 CHECK (closed IN (0, 1)),
            mode TEXT NOT NULL DEFAULT 'ordinary' CHECK (mode IN ('ordinary', 'gateway')),
            CHECK ((current_menu IS NULL) = (announcement_id IS NULL))
        )
    ''')
    columns = {row['name'] for row in db.execute('PRAGMA table_info(live_calls)')}
    if 'mode' not in columns:
        db.execute("ALTER TABLE live_calls ADD COLUMN mode TEXT NOT NULL DEFAULT 'ordinary'")


def create_live_call(db: sqlite3.Connection, call_id: str, edition_id: str, tick: int,
                     mode: str = 'ordinary') -> LiveCall:
    if not isinstance(call_id, str) or not call_id.strip():
        raise ValueError('call_id must be a nonempty string')
    if mode not in ('ordinary', 'gateway'):
        raise ValueError("mode must be 'ordinary' or 'gateway'")
    inserted = db.execute('''
        INSERT INTO live_calls (call_id, edition_id, tick, mode) VALUES (?, ?, ?, ?)
        ON CONFLICT(call_id) DO NOTHING
    ''', (call_id, edition_id, tick, mode))
    if not inserted.rowcount:
        raise RequestConflict('call_id is already in use')
    return LiveCall(call_id, edition_id, tick, None, None, False, mode)


def load_call(db: sqlite3.Connection, call_id: str) -> LiveCall:
    row = db.execute('''
        SELECT call_id, edition_id, tick, current_menu, announcement_id, closed, mode
        FROM live_calls WHERE call_id = ?
    ''', (call_id,)).fetchone()
    if row is None:
        raise KeyError(call_id)
    data = dict(row)
    data['closed'] = bool(data['closed'])
    return LiveCall(**data)


def set_announced_menu(db: sqlite3.Connection, call: LiveCall, receipt_id: int) -> LiveCall:
    receipt = load_receipt(db, receipt_id)
    if (call.closed or receipt.call_id != call.call_id or receipt.edition_id != call.edition_id
            or receipt.tick != call.tick):
        raise ValueError('announcement does not belong to this open call and tick')
    updated = db.execute('''
        UPDATE live_calls SET current_menu = ?, announcement_id = ?
        WHERE call_id = ? AND edition_id = ? AND tick = ? AND closed = 0
    ''', (receipt.announced_menu, receipt_id, call.call_id, call.edition_id, call.tick))
    if not updated.rowcount:
        raise ValueError('call no longer accepts the announcement')
    return load_call(db, call.call_id)
