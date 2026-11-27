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


def rebuild(from_snapshot: bool = False) -> dict:
    """Truncate the read models and replay the log. With from_snapshot, first
    restore the latest snapshot and replay only events after its last_seq."""
    started = time.perf_counter()
    with db.pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                db.hold_exclusive_barrier(cur)  # wait for in-flight writes, block new ones
                cur.execute("TRUNCATE " + ", ".join(PROJECTION_TABLES))
                after_seq = 0
                if from_snapshot:
                    cur.execute("SELECT last_seq FROM snapshot_meta WHERE id = 1")
                    meta = cur.fetchone()
                    if meta is None:
                        raise ValueError("no snapshot taken yet")
                    after_seq = meta["last_seq"]
                    for table in PROJECTION_TABLES:
                        cur.execute(f"INSERT INTO {table} SELECT * FROM snap_{table}")
                restored = time.perf_counter() - started
                projector = Projector(cur)
                replayed = 0
                with conn.cursor(name="replay") as log_cursor:
                    log_cursor.itersize = 5000
                    log_cursor.execute("SELECT * FROM events WHERE seq > %s ORDER BY seq",
                                       (after_seq,))
                    for ev in log_cursor:
                        projector.apply(ev)
                        replayed += 1
                projector.flush()
    return {"from_snapshot": from_snapshot, "snapshot_last_seq": after_seq,
            "restore_seconds": round(restored, 3), "events_replayed": replayed,
            "seconds": round(time.perf_counter() - started, 3)}


def take_snapshot() -> dict:
    """Copy every read model plus the log position it reflects.

    Taken under the exclusive barrier: no write transaction is in flight, so every
    event with seq <= last_seq is committed and already projected, and every later
    event will get a larger seq. (Without this pause an event with a smaller seq
    could commit after the snapshot and be skipped forever.)"""
    started = time.perf_counter()

    def work(cur):
        db.hold_exclusive_barrier(cur)
        cur.execute("SELECT COALESCE(max(seq), 0) AS last_seq FROM events")
        last_seq = cur.fetchone()["last_seq"]
        for table in PROJECTION_TABLES:
            cur.execute(f"CREATE TABLE IF NOT EXISTS snap_{table} (LIKE {table})")
            cur.execute(f"TRUNCATE snap_{table}")
            cur.execute(f"INSERT INTO snap_{table} SELECT * FROM {table}")
        totals = _hash_tables(cur, HASHED["totals"])
        cur.execute(
            "INSERT INTO snapshot_meta (id, last_seq, totals_sha256) VALUES (1, %s, %s) "
            "ON CONFLICT (id) DO UPDATE SET last_seq = EXCLUDED.last_seq, "
            "totals_sha256 = EXCLUDED.totals_sha256, taken_at = now()", (last_seq, totals))
        return {"last_seq": last_seq, "totals_sha256": totals}

    result = db.write_txn(work)
    return {**result, "seconds": round(time.perf_counter() - started, 3)}
