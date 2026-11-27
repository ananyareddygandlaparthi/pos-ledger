"""Closing business days at 02:00 store-local time."""
import logging
import threading
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app import db, eventlog
from app.config import settings
from app.models import log_row
from app.projector import Projector

log = logging.getLogger(__name__)

CLOSE_HOUR = 2


def current_time(cur) -> datetime:
    """Simulated time if the harness set one, otherwise real store-local time."""
    cur.execute("SELECT sim_now FROM clock WHERE id = 1")
    sim_now = cur.fetchone()["sim_now"]
    if sim_now is not None:
        return sim_now
    return datetime.now(ZoneInfo(settings.store_tz)).replace(tzinfo=None)


def last_closable_day(now: datetime) -> date:
    # At Tue 02:00, (now - 2h) is Tue 00:00, so Monday is the last closable day.
    return (now - timedelta(hours=CLOSE_HOUR)).date() - timedelta(days=1)


def close_through(store_id: int, through: date) -> bool:
    """Record a day_close event for one store. Safe to call from many replicas:
    the event_id is fixed, so only the first call has any effect."""
    row = log_row(
        event_id=f"close:{store_id}:{through.isoformat()}",
        type="day_close",
        store_id=store_id,
        business_date=through,
        payload={"store_id": store_id, "through": through.isoformat()},
    )

    def work(cur):
        db.hold_write_barrier(cur)
        db.lock_stores(cur, [store_id])   # an upload for this store is either fully before or after
        new_events, _, _ = eventlog.append(cur, [row])
        projector = Projector(cur)
        for ev in new_events:
            projector.apply(ev)
        projector.flush()
        return bool(new_events)

    return db.write_txn(work)


def close_due_days() -> list[dict]:
    with db.pool.connection() as conn, conn.cursor() as cur:
        target = last_closable_day(current_time(cur))
        cur.execute(
            "SELECT store_id FROM stores WHERE last_closed IS NULL OR last_closed < %s "
            "ORDER BY store_id", (target,))
        stores = [r["store_id"] for r in cur.fetchall()]
    closed = []
    for store_id in stores:
        if close_through(store_id, target):
            closed.append({"store_id": store_id, "through": target.isoformat()})
    return closed


def start_close_loop(stop: threading.Event) -> threading.Thread:
    def loop():
        while not stop.wait(settings.close_poll_seconds):
            try:
                close_due_days()
            except Exception:  # keep the loop alive; the next tick retries
                log.exception("day close loop failed")

    thread = threading.Thread(target=loop, name="day-close", daemon=True)
    thread.start()
    return thread
