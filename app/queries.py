"""Read side. Every function runs in one REPEATABLE READ snapshot."""
from datetime import date

from app import db


def store_day(store_id: int, day: date) -> dict:
    def work(cur):
        cur.execute("SELECT last_closed FROM stores WHERE store_id = %s", (store_id,))
        store = cur.fetchone()
        last_closed = store["last_closed"] if store else None

        cur.execute("SELECT * FROM store_day_totals WHERE store_id = %s AND business_date = %s",
                    (store_id, day))
        row = cur.fetchone() or {"sales_minor": 0, "returns_minor": 0, "voids_minor": 0,
                                 "reported_minor": None}
        own_net = row["sales_minor"] - row["returns_minor"] - row["voids_minor"]

        cur.execute("SELECT source_event_id, kind, original_date, amount_minor FROM adjustments "
                    "WHERE store_id = %s AND booked_on = %s ORDER BY source_event_id, kind, cause_seq",
                    (store_id, day))
        booked_here = cur.fetchall()
        cur.execute("SELECT source_event_id, kind, booked_on, amount_minor FROM adjustments "
                    "WHERE store_id = %s AND original_date = %s ORDER BY source_event_id, kind, cause_seq",
                    (store_id, day))
        for_this_day = cur.fetchall()

        return {
            "store_id": store_id,
            "business_date": day.isoformat(),
            "status": "CLOSED" if last_closed is not None and day <= last_closed else "OPEN",
            "own": {"sales_minor": row["sales_minor"], "returns_minor": row["returns_minor"],
                    "voids_minor": row["voids_minor"], "net_minor": own_net},
            "adjustments_booked_here": booked_here,
            "adjustments_for_this_day": for_this_day,
            # What finance sees for this day (own events + corrections booked today).
            "booked_total_minor": own_net + sum(a["amount_minor"] for a in booked_here),
            # What this day really earned (own events + late events that belong to it).
            "corrected_total_minor": own_net + sum(a["amount_minor"] for a in for_this_day),
            # Frozen at close; never changes afterwards.
            "reported_total_minor": row["reported_minor"],
        }
    return db.read_txn(work)


TOTALS_SQL = """
WITH days AS (
    SELECT store_id, business_date AS d FROM store_day_totals
    UNION
    SELECT store_id, original_date FROM adjustments
),
booked AS (SELECT store_id, booked_on AS d, SUM(amount_minor) AS s FROM adjustments GROUP BY 1, 2),
belongs AS (SELECT store_id, original_date AS d, SUM(amount_minor) AS s FROM adjustments GROUP BY 1, 2)
SELECT days.store_id, days.d AS business_date,
       COALESCE(t.sales_minor - t.returns_minor - t.voids_minor, 0) AS own_net_minor,
       COALESCE(t.sales_minor - t.returns_minor - t.voids_minor, 0) + COALESCE(booked.s, 0)
           AS booked_total_minor,
       COALESCE(t.sales_minor - t.returns_minor - t.voids_minor, 0) + COALESCE(belongs.s, 0)
           AS corrected_total_minor,
       t.reported_minor AS reported_total_minor,
       CASE WHEN s.last_closed >= days.d THEN 'CLOSED' ELSE 'OPEN' END AS status
FROM days
JOIN stores s ON s.store_id = days.store_id
LEFT JOIN store_day_totals t ON t.store_id = days.store_id AND t.business_date = days.d
LEFT JOIN booked  ON booked.store_id  = days.store_id AND booked.d  = days.d
LEFT JOIN belongs ON belongs.store_id = days.store_id AND belongs.d = days.d
ORDER BY days.store_id, days.d
"""


def all_totals() -> list[dict]:
    def work(cur):
        cur.execute(TOTALS_SQL)
        return [{**r, "business_date": r["business_date"].isoformat()} for r in cur.fetchall()]
    return db.read_txn(work)


CARDS_SQL = """
SELECT g.*, COALESCE((SELECT array_agg(DISTINCT e.store_id ORDER BY e.store_id)
                        FROM events e
                       WHERE e.type = 'giftcard_redeem' AND e.card_id = g.card_id), '{}') AS stores
FROM giftcards g
"""


def giftcard(card_id: str) -> dict | None:
    def work(cur):
        cur.execute(CARDS_SQL + " WHERE g.card_id = %s", (card_id,))
        card = cur.fetchone()
        return _card_view(card) if card else None
    return db.read_txn(work)


def all_giftcards() -> list[dict]:
    def work(cur):
        cur.execute(CARDS_SQL + " ORDER BY g.card_id")
        return [_card_view(c) for c in cur.fetchall()]
    return db.read_txn(work)


def flagged_giftcards() -> list[dict]:
    def work(cur):
        cur.execute(CARDS_SQL + " WHERE g.redeemed_minor > g.issued_minor ORDER BY g.card_id")
        return [_card_view(c) for c in cur.fetchall()]
    return db.read_txn(work)


def all_loyalty() -> list[dict]:
    def work(cur):
        cur.execute("SELECT * FROM loyalty_accounts ORDER BY account_id")
        return [_loyalty_view(a) for a in cur.fetchall()]
    return db.read_txn(work)


def _card_view(card: dict) -> dict:
    balance = card["issued_minor"] - card["redeemed_minor"]
    stores = card["stores"]
    return {
        "card_id": card["card_id"],
        "issued_minor": card["issued_minor"],
        "redeemed_minor": card["redeemed_minor"],
        "offline_redeemed_minor": card["offline_redeemed_minor"],
        "online_redeemed_minor": card["online_redeemed_minor"],
        "balance_minor": balance,
        "overspend_minor": max(0, -balance),
        "flagged": balance < 0,
        "offline_frozen": balance < 0,
        "redeemed_at_stores": stores,
    }


def loyalty(account_id: str) -> dict | None:
    def work(cur):
        cur.execute("SELECT * FROM loyalty_accounts WHERE account_id = %s", (account_id,))
        acct = cur.fetchone()
        return _loyalty_view(acct) if acct else None
    return db.read_txn(work)


def flagged_loyalty() -> list[dict]:
    def work(cur):
        cur.execute("SELECT * FROM loyalty_accounts WHERE burned_points > earned_points "
                    "ORDER BY account_id")
        return [_loyalty_view(a) for a in cur.fetchall()]
    return db.read_txn(work)


def _loyalty_view(acct: dict) -> dict:
    balance = acct["earned_points"] - acct["burned_points"]
    return {"account_id": acct["account_id"], "earned_points": acct["earned_points"],
            "burned_points": acct["burned_points"], "balance_points": balance,
            "negative": balance < 0, "online_burn_blocked": balance < 0}


def parked() -> list[dict]:
    def work(cur):
        cur.execute("SELECT p.*, e.occurred_at, e.received_at FROM parked_events p "
                    "JOIN events e USING (event_id) ORDER BY p.parked_seq")
        return cur.fetchall()
    return db.read_txn(work)


def quarantined() -> list[dict]:
    def work(cur):
        cur.execute("SELECT * FROM quarantine ORDER BY event_id")
        return cur.fetchall()
    return db.read_txn(work)


def conflicts() -> list[dict]:
    def work(cur):
        cur.execute("SELECT * FROM ingest_conflicts ORDER BY event_id")
        return cur.fetchall()
    return db.read_txn(work)
