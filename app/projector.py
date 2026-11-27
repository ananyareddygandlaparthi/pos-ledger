"""The projector: turns events from the log into read-model rows.

This is the ONLY place business rules live. Live ingest and a full rebuild
both call Projector.apply(event) in seq order, so they always produce the
same tables.

Rules
-----
sale       + amount on the sale's business day; then settles the sale's returns/voids.
return     - amount on the return's own business day (when the cash left the till).
void       cancels the whole sale on the SALE's business day.
           Returns/voids for an unknown sale are parked until the sale arrives.
day_close  closes every business day <= the given date for that store.

Any effect on a closed day becomes an adjustment booked on the store's next
open day (last_closed + 1), linked to the original day.

Order independence for returns/voids
------------------------------------
Whether a return or void is accepted is decided by `_settle_sale`, which
replays ALL of the sale's known returns/voids in the order they HAPPENED
(occurred_at, then event_id), not the order they arrived:
  - a return is accepted if the sale is not voided and it fits in what is left;
  - a void is accepted if the sale is not already voided and has no accepted returns.
When a late arrival changes an earlier decision, only the difference is booked
(a reversal), so the final result is the same for every arrival order.

Gift cards and loyalty are plain sums (order-independent by nature). They are
aggregated and written in sorted key order at the end (flush) so concurrent
batches cannot deadlock on those rows.
"""
from collections import defaultdict
from datetime import date, timedelta

from psycopg import sql

DAY_COLUMNS = {"sales_minor", "returns_minor", "voids_minor"}


class Projector:
    def __init__(self, cur):
        self.cur = cur
        self._last_closed: dict[int, date | None] = {}
        # store_id -> sale ids that parked returns/voids are waiting for
        self._waiting: dict[int, set[str]] = {}
        # (store_id, day, column) -> amount not yet written. Sums, so the moment of
        # writing does not matter; written before any close of that store and at flush.
        self._day_deltas = defaultdict(int)
        # card_id -> [issued, redeemed, offline_redeemed, online_redeemed]
        self._card_deltas = defaultdict(lambda: [0, 0, 0, 0])
        # account_id -> [earned, burned]
        self._loyalty_deltas = defaultdict(lambda: [0, 0])

    def apply(self, ev: dict) -> None:
        getattr(self, "_on_" + ev["type"])(ev)

    # ---- store days -------------------------------------------------------

    def _store_last_closed(self, store_id: int) -> date | None:
        # Safe to cache: the caller holds this store's lock for the whole transaction.
        if store_id not in self._last_closed:
            self.cur.execute(
                "INSERT INTO stores (store_id) VALUES (%s) ON CONFLICT DO NOTHING", (store_id,))
            self.cur.execute("SELECT last_closed FROM stores WHERE store_id = %s", (store_id,))
            self._last_closed[store_id] = self.cur.fetchone()["last_closed"]
        return self._last_closed[store_id]

    def _waiting_for(self, store_id: int) -> set[str]:
        # Same reasoning as above: parked rows of a locked store can't change under us.
        if store_id not in self._waiting:
            self.cur.execute("SELECT waiting_on FROM parked_events WHERE store_id = %s", (store_id,))
            self._waiting[store_id] = {r["waiting_on"] for r in self.cur.fetchall()}
        return self._waiting[store_id]

    def _flush_days(self, store_id: int | None = None) -> None:
        keys = sorted(k for k in self._day_deltas if store_id is None or k[0] == store_id)
        for key in keys:
            store, day, column = key
            self.cur.execute(
                sql.SQL(
                    "INSERT INTO store_day_totals (store_id, business_date, {col}) "
                    "VALUES (%s, %s, %s) ON CONFLICT (store_id, business_date) "
                    "DO UPDATE SET {col} = store_day_totals.{col} + EXCLUDED.{col}"
                ).format(col=sql.Identifier(column)),
                (store, day, self._day_deltas.pop(key)))

    def _book(self, *, store_id, day, column, amount, source_event_id, kind, cause_seq):
        """Add `amount` to `column` of (store, day) - or, if that day is closed, write
        an adjustment on the next open day. `amount` may be negative (a reversal)."""
        assert column in DAY_COLUMNS
        last_closed = self._store_last_closed(store_id)
        if last_closed is not None and day <= last_closed:
            booked_on = last_closed + timedelta(days=1)
            self._day_deltas[(store_id, booked_on, "sales_minor")] += 0  # make sure the row exists
            effect_on_net = amount if column == "sales_minor" else -amount
            self.cur.execute(
                "INSERT INTO adjustments (source_event_id, kind, cause_seq, store_id, booked_on, "
                "original_date, amount_minor) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (source_event_id, kind, cause_seq, store_id, booked_on, day, effect_on_net))
        else:
            self._day_deltas[(store_id, day, column)] += amount

    # ---- sales, returns, voids --------------------------------------------

    def _on_sale(self, ev):
        self.cur.execute(
            "INSERT INTO sales (sale_id, store_id, business_date, amount_minor) "
            "VALUES (%s, %s, %s, %s)",
            (ev["event_id"], ev["store_id"], ev["business_date"], ev["amount_minor"]))
        self._book(store_id=ev["store_id"], day=ev["business_date"], column="sales_minor",
                   amount=ev["amount_minor"], source_event_id=ev["event_id"], kind="sale",
                   cause_seq=ev["seq"])
        # Any return/void logged before this sale was parked (the sale did not exist),
        # so the sale only needs settling if something was waiting for it.
        waiting = self._waiting_for(ev["store_id"])
        if ev["event_id"] in waiting:
            waiting.discard(ev["event_id"])
            self.cur.execute("DELETE FROM parked_events WHERE waiting_on = %s AND store_id = %s",
                             (ev["event_id"], ev["store_id"]))
            self._settle_sale(ev["event_id"], ev["store_id"], ev["seq"])

    def _on_return(self, ev):
        self._on_return_or_void(ev)

    def _on_void(self, ev):
        self._on_return_or_void(ev)

    def _on_return_or_void(self, ev):
        # Only same-store sales are visible: everything read here is protected by the
        # store lock we hold, which keeps live ingest and rebuild identical.
        self.cur.execute("SELECT 1 FROM sales WHERE sale_id = %s AND store_id = %s",
                         (ev["ref_sale_id"], ev["store_id"]))
        if self.cur.fetchone() is None:
            self.cur.execute(
                "INSERT INTO parked_events (event_id, store_id, waiting_on, type, parked_seq) "
                "VALUES (%s, %s, %s, %s, %s)",
                (ev["event_id"], ev["store_id"], ev["ref_sale_id"], ev["type"], ev["seq"]))
            self._waiting_for(ev["store_id"]).add(ev["ref_sale_id"])
            return
        self._settle_sale(ev["ref_sale_id"], ev["store_id"], ev["seq"])

    def _settle_sale(self, sale_id: str, store_id: int, upto_seq: int) -> None:
        """Re-decide every return/void of this sale (known up to upto_seq) in
        occurred_at order, and book only what changed."""
        self.cur.execute("SELECT * FROM sales WHERE sale_id = %s", (sale_id,))
        sale = self.cur.fetchone()
        self.cur.execute(
            "SELECT * FROM events WHERE ref_sale_id = %s AND store_id = %s "
            "AND type IN ('return', 'void') AND seq <= %s ORDER BY occurred_at, event_id",
            (sale_id, store_id, upto_seq))
        linked = self.cur.fetchall()
        if not linked:
            return

        # 1. Decide, in the order things happened.
        decisions = {}
        returned, voided = 0, False
        for e in linked:
            if e["type"] == "return":
                if voided:
                    decisions[e["event_id"]] = (False, "sale_already_voided")
                elif returned + e["amount_minor"] > sale["amount_minor"]:
                    decisions[e["event_id"]] = (False, "return_exceeds_sale")
                else:
                    decisions[e["event_id"]] = (True, None)
                    returned += e["amount_minor"]
            else:
                if voided:
                    decisions[e["event_id"]] = (False, "sale_already_voided")
                elif returned > 0:
                    decisions[e["event_id"]] = (False, "sale_has_returns")
                else:
                    decisions[e["event_id"]] = (True, None)
                    voided = True

        # 2. Book only the difference from what was decided before.
        self.cur.execute("SELECT event_id, accepted FROM sale_links WHERE sale_id = %s", (sale_id,))
        before = {r["event_id"]: r["accepted"] for r in self.cur.fetchall()}
        for e in linked:
            accepted, reason = decisions[e["event_id"]]
            was_accepted = before.get(e["event_id"], False)
            if accepted != was_accepted:
                self._book_link(e, sale, sign=+1 if accepted else -1, cause_seq=upto_seq)
            self.cur.execute(
                "INSERT INTO sale_links (event_id, sale_id, type, accepted, reason) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (event_id) "
                "DO UPDATE SET accepted = EXCLUDED.accepted, reason = EXCLUDED.reason",
                (e["event_id"], sale_id, e["type"], accepted, reason))
            if accepted:
                self.cur.execute("DELETE FROM quarantine WHERE event_id = %s", (e["event_id"],))
            else:
                self.cur.execute(
                    "INSERT INTO quarantine (event_id, reason) VALUES (%s, %s) ON CONFLICT "
                    "(event_id) DO UPDATE SET reason = EXCLUDED.reason", (e["event_id"], reason))

        self.cur.execute("UPDATE sales SET returned_minor = %s, voided = %s WHERE sale_id = %s",
                         (returned, voided, sale_id))

    def _book_link(self, e, sale, *, sign, cause_seq):
        if e["type"] == "return":
            column, day, amount = "returns_minor", e["business_date"], e["amount_minor"]
        else:  # a void erases the sale on the sale's own day
            column, day, amount = "voids_minor", sale["business_date"], sale["amount_minor"]
        self._book(store_id=sale["store_id"], day=day, column=column, amount=sign * amount,
                   source_event_id=e["event_id"],
                   kind=e["type"] if sign > 0 else e["type"] + "_reversal",
                   cause_seq=cause_seq)

    # ---- day close --------------------------------------------------------

    def _on_day_close(self, ev):
        store_id, through = ev["store_id"], ev["business_date"]
        last_closed = self._store_last_closed(store_id)
        if last_closed is not None and through <= last_closed:
            return
        self._flush_days(store_id)   # totals must be complete before they are frozen
        self.cur.execute(
            """
            UPDATE store_day_totals d
               SET status = 'CLOSED',
                   reported_minor = d.sales_minor - d.returns_minor - d.voids_minor
                       + COALESCE((SELECT SUM(a.amount_minor) FROM adjustments a
                                    WHERE a.store_id = d.store_id
                                      AND a.booked_on = d.business_date), 0)
             WHERE d.store_id = %s AND d.business_date <= %s AND d.status = 'OPEN'
            """, (store_id, through))
        self.cur.execute("UPDATE stores SET last_closed = %s WHERE store_id = %s",
                         (through, store_id))
        self._last_closed[store_id] = through

    # ---- gift cards and loyalty (commutative counters) --------------------

    def _on_giftcard_issue(self, ev):
        self._card_deltas[ev["card_id"]][0] += ev["amount_minor"]

    def _on_giftcard_redeem(self, ev):
        d = self._card_deltas[ev["card_id"]]
        d[1] += ev["amount_minor"]
        d[2 if ev["offline"] else 3] += ev["amount_minor"]

    def _on_loyalty_earn(self, ev):
        self._loyalty_deltas[ev["account_id"]][0] += ev["points"]

    def _on_loyalty_burn(self, ev):
        self._loyalty_deltas[ev["account_id"]][1] += ev["points"]

    def flush(self) -> None:
        """Write all pending sums. Must be called before the transaction commits."""
        self._flush_days()
        for card_id in sorted(self._card_deltas):
            issued, redeemed, offline, online = self._card_deltas[card_id]
            self.cur.execute(
                """
                INSERT INTO giftcards (card_id, issued_minor, redeemed_minor,
                                       offline_redeemed_minor, online_redeemed_minor)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (card_id) DO UPDATE SET
                    issued_minor = giftcards.issued_minor + EXCLUDED.issued_minor,
                    redeemed_minor = giftcards.redeemed_minor + EXCLUDED.redeemed_minor,
                    offline_redeemed_minor = giftcards.offline_redeemed_minor + EXCLUDED.offline_redeemed_minor,
                    online_redeemed_minor = giftcards.online_redeemed_minor + EXCLUDED.online_redeemed_minor
                """, (card_id, issued, redeemed, offline, online))
        for account_id in sorted(self._loyalty_deltas):
            earned, burned = self._loyalty_deltas[account_id]
            self.cur.execute(
                """
                INSERT INTO loyalty_accounts (account_id, earned_points, burned_points)
                VALUES (%s, %s, %s)
                ON CONFLICT (account_id) DO UPDATE SET
                    earned_points = loyalty_accounts.earned_points + EXCLUDED.earned_points,
                    burned_points = loyalty_accounts.burned_points + EXCLUDED.burned_points
                """, (account_id, earned, burned))
        self._card_deltas.clear()
        self._loyalty_deltas.clear()
