"""Rebuilding read models from the log, and fingerprinting them."""
import hashlib
import time

from app import db
from app.projector import Projector

PROJECTION_TABLES = [
    "stores", "sales", "sale_links", "store_day_totals", "adjustments",
    "parked_events", "quarantine", "giftcards", "loyalty_accounts",
]

# Fixed column lists and sort orders: the hash must not depend on physical row order.
HASHED = {
    "totals": [
        ("store_day_totals", "store_id, business_date, sales_minor, returns_minor, voids_minor, "
                             "status, reported_minor", "store_id, business_date"),
        ("adjustments", "source_event_id, kind, cause_seq, store_id, booked_on, original_date, "
                        "amount_minor", "source_event_id, kind, cause_seq"),
    ],
    "all": [
        ("stores", "store_id, last_closed", "store_id"),
        ("sales", "sale_id, store_id, business_date, amount_minor, returned_minor, voided", "sale_id"),
        ("sale_links", "event_id, sale_id, type, accepted, reason", "event_id"),
        ("parked_events", "event_id, store_id, waiting_on, type, parked_seq", "event_id"),
        ("quarantine", "event_id, reason", "event_id"),
        ("giftcards", "card_id, issued_minor, redeemed_minor, offline_redeemed_minor, "
                      "online_redeemed_minor", "card_id"),
        ("loyalty_accounts", "account_id, earned_points, burned_points", "account_id"),
    ],
}


def _hash_tables(cur, tables) -> str:
    h = hashlib.sha256()
    for table, columns, order in tables:
        h.update(f"#{table}\n".encode())
        cur.execute(f"SELECT {columns} FROM {table} ORDER BY {order}")
        for row in cur:
            line = "|".join("" if v is None else str(v) for v in row.values())
            h.update((line + "\n").encode())
    return h.hexdigest()


def hashes() -> dict:
    def work(cur):
        totals = _hash_tables(cur, HASHED["totals"])
        everything = _hash_tables(cur, HASHED["totals"] + HASHED["all"])
        cur.execute("SELECT count(*) AS n, COALESCE(max(seq), 0) AS max_seq FROM events")
        log = cur.fetchone()
        return {"totals_sha256": totals, "all_projections_sha256": everything,
                "events": log["n"], "max_seq": log["max_seq"]}
    return db.read_txn(work)


def rebuild() -> dict:
    started = time.perf_counter()
    with db.pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                db.hold_exclusive_barrier(cur)  # wait for in-flight writes, block new ones
                cur.execute("TRUNCATE " + ", ".join(PROJECTION_TABLES))
                projector = Projector(cur)
                replayed = 0
                with conn.cursor(name="replay") as log_cursor:
                    log_cursor.itersize = 5000
                    log_cursor.execute("SELECT * FROM events ORDER BY seq")
                    for ev in log_cursor:
                        projector.apply(ev)
                        replayed += 1
                projector.flush()
    return {"events_replayed": replayed,
            "seconds": round(time.perf_counter() - started, 3)}
