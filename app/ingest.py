"""Batch ingest: exactly-once effects on top of at-least-once delivery."""
from app import db, eventlog
from app.models import EventIn, till_event_row
from app.projector import Projector


def ingest_batch(events: list[EventIn]) -> dict:
    rows = [till_event_row(ev) for ev in events]
    store_ids = {r["store_id"] for r in rows}

    def work(cur):
        db.hold_write_barrier(cur)        # a rebuild cannot run halfway through us
        db.lock_stores(cur, store_ids)    # per-store, sorted: no global lock, no deadlock
        new_events, _, conflicts = eventlog.append(cur, rows)
        projector = Projector(cur)
        for ev in new_events:             # only NEW events change anything
            projector.apply(ev)
        projector.flush()
        return {
            "received": len(rows),
            "accepted": len(new_events),
            "duplicates": len(rows) - len(new_events) - len(conflicts),
            "conflicts": conflicts,
        }

    # One transaction: the whole batch becomes visible at once, or not at all.
    return db.write_txn(work)
