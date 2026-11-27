"""HTTP routes. Thin: validation happens in models, rules in the projector."""
import threading
from contextlib import asynccontextmanager
from datetime import date

from fastapi import Depends, FastAPI, HTTPException, Request

from app import dayclose, db, giftcard, ingest, queries, rebuild
from app.config import settings
from app.models import BatchIn, ClockIn, CloseIn, IssueCardIn, OnlineRedeemIn

_stop = threading.Event()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.pool.open(wait=True, timeout=60)
    dayclose.start_close_loop(_stop)
    yield
    _stop.set()
    db.pool.close()


app = FastAPI(title="POS Ledger", lifespan=lifespan)


@app.middleware("http")
async def tag_replica(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Replica"] = settings.replica
    return response


def require_admin():
    if not settings.allow_admin:
        raise HTTPException(status_code=403, detail="admin endpoints disabled")


def not_found(value):
    if value is None:
        raise HTTPException(status_code=404, detail="not found")
    return value


# ---- health -----------------------------------------------------------------

@app.get("/health")
def health():
    with db.pool.connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok", "replica": settings.replica}


# ---- ingest -----------------------------------------------------------------

@app.post("/events/batch")
def post_batch(batch: BatchIn):
    return {**ingest.ingest_batch(batch.events), "replica": settings.replica}


# ---- store totals -----------------------------------------------------------

@app.get("/stores/{store_id}/days/{business_date}")
def get_store_day(store_id: int, business_date: date):
    return queries.store_day(store_id, business_date)


@app.get("/totals")
def get_totals():
    return queries.all_totals()


@app.get("/parked")
def get_parked():
    return queries.parked()


@app.get("/quarantine")
def get_quarantine():
    return queries.quarantined()


@app.get("/conflicts")
def get_conflicts():
    return queries.conflicts()


# ---- gift cards ---------------------------------------------------------------

@app.get("/giftcards")
def get_cards():
    return queries.all_giftcards()


@app.get("/giftcards/offline-rules")
def get_offline_rules():
    return giftcard.offline_rules()


@app.get("/giftcards/flagged")
def get_flagged_cards():
    return queries.flagged_giftcards()


@app.get("/giftcards/{card_id}")
def get_card(card_id: str):
    return not_found(queries.giftcard(card_id))


@app.post("/giftcards/{card_id}/redeem")
def post_online_redeem(card_id: str, req: OnlineRedeemIn):
    return giftcard.redeem_online(card_id, req)


# ---- loyalty ------------------------------------------------------------------

@app.get("/loyalty")
def get_all_loyalty():
    return queries.all_loyalty()


@app.get("/loyalty/flagged")
def get_flagged_loyalty():
    return queries.flagged_loyalty()


@app.get("/loyalty/{account_id}")
def get_loyalty(account_id: str):
    return not_found(queries.loyalty(account_id))


# ---- admin (tests / harness / operations) ----------------------------------------

admin = [Depends(require_admin)]


@app.post("/admin/giftcards", dependencies=admin)
def post_issue_card(req: IssueCardIn):
    return giftcard.issue_card(req)


@app.post("/admin/clock", dependencies=admin)
def post_clock(req: ClockIn):
    def work(cur):
        db.hold_write_barrier(cur)
        cur.execute("UPDATE clock SET sim_now = %s WHERE id = 1", (req.now,))
    db.write_txn(work)
    # Close anything that is now due straight away, so callers can rely on it.
    return {"now": req.now, "closed": dayclose.close_due_days()}


@app.post("/admin/close", dependencies=admin)
def post_close(req: CloseIn):
    return {"closed": dayclose.close_through(req.store_id, req.through)}


@app.post("/admin/snapshot", dependencies=admin)
def post_snapshot():
    return rebuild.take_snapshot()


@app.post("/admin/rebuild", dependencies=admin)
def post_rebuild(from_snapshot: bool = False):
    before = rebuild.hashes()
    try:
        result = rebuild.rebuild(from_snapshot=from_snapshot)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    after = rebuild.hashes()
    return {**result, "before": before, "after": after,
            "identical": before["all_projections_sha256"] == after["all_projections_sha256"]}


@app.get("/admin/hash", dependencies=admin)
def get_hash():
    return rebuild.hashes()


@app.post("/admin/reset", dependencies=admin)
def post_reset(req: ClockIn | None = None):
    """Wipe everything (tests and harness only)."""
    def work(cur):
        db.hold_exclusive_barrier(cur)
        cur.execute("TRUNCATE events, giftcard_auth, ingest_conflicts, snapshot_meta, "
                    + ", ".join(rebuild.PROJECTION_TABLES) + " RESTART IDENTITY")
        cur.execute("UPDATE clock SET sim_now = %s WHERE id = 1", (req.now if req else None,))
    db.write_txn(work)
    return {"reset": True}
