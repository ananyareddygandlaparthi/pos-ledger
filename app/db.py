"""Connection pool, transaction helpers and the advisory locks we rely on."""
import time

from psycopg import errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import settings

pool = ConnectionPool(
    conninfo=settings.database_url,
    min_size=1,
    max_size=settings.pool_size,
    kwargs={"row_factory": dict_row},
    open=False,
)

RETRYABLE = (errors.DeadlockDetected, errors.SerializationFailure)


def write_txn(fn, retries: int = 5):
    """Run fn(cursor) in one transaction; retry if Postgres reports a deadlock."""
    for attempt in range(retries):
        try:
            with pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        return fn(cur)
        except RETRYABLE:
            if attempt == retries - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def read_txn(fn):
    """Run fn(cursor) in a read-only REPEATABLE READ transaction, so every
    statement in fn sees the same committed snapshot (never half a batch)."""
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                return fn(cur)


# ---- Advisory locks (released automatically at commit/rollback) -----------
# Namespace 0: rebuild barrier. Writers take it shared, rebuild/reset exclusive.
# Namespace 1: one lock per store. Serialises everything that changes a store's totals.
# Namespace 2: one lock per gift card for online authorisation.

def hold_write_barrier(cur):
    cur.execute("SELECT pg_advisory_xact_lock_shared(0, 0)")


def hold_exclusive_barrier(cur):
    cur.execute("SELECT pg_advisory_xact_lock(0, 0)")


def lock_stores(cur, store_ids):
    # Always lock in sorted order so two transactions can never deadlock on stores.
    for store_id in sorted({s for s in store_ids if s is not None}):
        cur.execute("SELECT pg_advisory_xact_lock(1, %s)", (store_id,))


def lock_card(cur, card_id: str):
    cur.execute("SELECT pg_advisory_xact_lock(2, hashtext(%s))", (card_id,))
