"""Gift cards: exact online authorisation + rules for offline tills.

Online:  the till asks "may card C pay X?" and waits. We lock the card, check the
         balance, and either append the redemption to the log or decline.
Offline: the till cannot ask. It may approve at most min(cached balance, L) per
         card for the whole outage. With k stores offline at once, the worst
         overspend is k*min(L, B) - B <= (k-1)*L. Uploads are always accepted
         (the goods are gone); a negative balance is the overspend and is flagged.
"""
from app import db, eventlog
from app.config import settings
from app.models import IssueCardIn, OnlineRedeemIn, log_row
from app.projector import Projector


def _append_and_project(cur, row) -> bool:
    new_events, _, _ = eventlog.append(cur, [row])
    projector = Projector(cur)
    for ev in new_events:
        projector.apply(ev)
    projector.flush()
    return bool(new_events)


def issue_card(req: IssueCardIn) -> dict:
    row = log_row(event_id=f"issue:{req.card_id}", type="giftcard_issue",
                  card_id=req.card_id, amount_minor=req.amount_minor,
                  payload=req.model_dump(mode="json"))

    def work(cur):
        db.hold_write_barrier(cur)
        return {"issued": _append_and_project(cur, row), "card_id": req.card_id}

    return db.write_txn(work)


def redeem_online(card_id: str, req: OnlineRedeemIn) -> dict:
    def work(cur):
        db.hold_write_barrier(cur)
        db.lock_card(cur, card_id)  # serialises online auths (and retries) for this card

        cur.execute("SELECT * FROM giftcard_auth WHERE event_id = %s", (req.event_id,))
        previous = cur.fetchone()
        if previous:  # a retry: same answer as the first time
            return _decision_view(previous)

        cur.execute("SELECT issued_minor, redeemed_minor FROM giftcards "
                    "WHERE card_id = %s FOR UPDATE", (card_id,))
        card = cur.fetchone()
        if card is None:
            approved, reason, balance = False, "unknown_card", None
        else:
            balance = card["issued_minor"] - card["redeemed_minor"]
            if balance < 0:
                approved, reason = False, "card_frozen_overspent"
            elif balance < req.amount_minor:
                approved, reason = False, "insufficient_balance"
            else:
                approved, reason = True, None
                _append_and_project(cur, log_row(
                    event_id=req.event_id, type="giftcard_redeem", store_id=req.store_id,
                    terminal_id=req.terminal_id, occurred_at=req.occurred_at,
                    business_date=req.occurred_at.date(), amount_minor=req.amount_minor,
                    card_id=card_id, offline=False,
                    payload={**req.model_dump(mode="json"), "card_id": card_id,
                             "type": "giftcard_redeem", "offline": False}))
                balance -= req.amount_minor

        cur.execute(
            "INSERT INTO giftcard_auth (event_id, card_id, amount_minor, approved, reason, "
            "balance_after_minor) VALUES (%s, %s, %s, %s, %s, %s) RETURNING *",
            (req.event_id, card_id, req.amount_minor, approved, reason, balance))
        return _decision_view(cur.fetchone())

    return db.write_txn(work)


def _decision_view(row: dict) -> dict:
    return {"event_id": row["event_id"], "card_id": row["card_id"],
            "amount_minor": row["amount_minor"], "approved": row["approved"],
            "reason": row["reason"], "balance_after_minor": row["balance_after_minor"]}


def offline_rules() -> dict:
    """What a till downloads while online, to use during an outage."""
    def work(cur):
        cur.execute("SELECT card_id, issued_minor - redeemed_minor AS balance_minor "
                    "FROM giftcards ORDER BY card_id")
        cards = cur.fetchall()
        return {
            "offline_limit_per_card_minor": settings.offline_card_limit_minor,
            "assumed_max_offline_stores_per_card": settings.max_offline_stores_per_card,
            "worst_case_overspend_per_card_minor":
                (settings.max_offline_stores_per_card - 1) * settings.offline_card_limit_minor,
            "balances": {c["card_id"]: c["balance_minor"] for c in cards},
            "frozen": [c["card_id"] for c in cards if c["balance_minor"] < 0],
        }
    return db.read_txn(work)
