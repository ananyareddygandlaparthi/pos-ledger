# Initial analysis (before implementation)

> **Provenance:** this is the analysis I wrote in my planning notes on **27 Nov, 22:30–23:14 IST**,
> before any code. The first code commit is `4c9c707` at 28 Nov 00:54. The notes lived outside the
> repo, so this condensed copy was committed later. The section "What changed during implementation"
> at the end was added afterwards and is labelled as such. Everything above it is the pre-coding plan.

## The hard core
Each requirement looks small. These are the parts that are actually hard:

1. **Exactly-once on top of duplicates, with 2 replicas.** Two copies of one event can hit both
   replicas in the same millisecond. An in-memory "have I seen it?" check counts it twice.
   → Dedupe in the **database**: `event_id` is the primary key, `INSERT … ON CONFLICT DO NOTHING`,
   and only rows actually inserted touch the totals. One transaction per batch, which also means no
   reader ever sees a half-applied batch.
2. **Gift-card overspend while offline.** Offline stores can't coordinate, so it can't be prevented,
   only bounded. → Each store approves at most `min(cached balance, L)` per card while offline.
   With k stores offline, overspend ≤ (k−1)·L. A hard cap H needs an explicit assumption (≤ K stores per
   card per outage, L = H/(K−1)). Above that, overspend is detected and flagged. Online stays exact.
3. **Loyalty that converges in any order.** "Reject a burn if the balance is too low" depends on arrival order.
   → Balance = Σ earns − Σ burns (a PN-counter). Negative is allowed and flagged, and repaid by later earns.
4. **Deterministic rebuild (same SHA-256).** Any hidden time, randomness, float or processing order breaks it.
   → Replay by `seq` with the same code as live ingest; integers only; no `now()` in calculations;
   **day close is itself a log event**, so "was Monday already closed?" is in the log too.

Supporting requirements: park returns and voids that arrive before their sale, then resolve them in the
same transaction. Never change a closed day; book an adjustment on the next open day, linked to the original
day. Money is integer minor units.

## Constraints that shaped the design
- **2 replicas:** every guarantee must come from Postgres (constraints, locks, transactions), never server memory.
- **No global lock:** per-store advisory locks, taken in sorted order so two replicas can't deadlock.
- **50 rps reads during ingest:** readers only ever see committed batches.
- **24 hours:** Level 1 first, then add more. Keep the code plain enough to explain every line.

## Planned architecture
nginx → two identical stateless FastAPI replicas → Postgres 16 (`events` log as the source of truth,
plus rebuildable read models). Batch flow: begin, then lock stores in sorted order, then insert ignoring duplicates,
then project new events (sale → day total or adjustment; return/void → apply or park; card and loyalty →
counters), then commit.

## Assumptions decided up front
1. An event's business day is the calendar date of its store-local time. It closes at 02:00 the next day.
2. Tills generate globally unique `event_id`s.
3. A return or void always names its sale.
4. The offline gift-card bound assumes at most K stores per card per outage.
5. Offline redemptions are always accepted on upload, because the goods are gone.

---

## What changed during implementation (added afterwards)
- **Returns and voids are decided by `occurred_at`, not arrival.** My first version applied them in
  arrival order. The test `test_arrival_order_does_not_matter` showed that a conflicting return and void
  could end differently depending on which arrived first. Now every change to a sale replays its links in
  time order and books only the difference (`_settle_sale`).
- **Online gift-card authorisation** went from a single conditional `UPDATE` to card lock + `FOR UPDATE` +
  a stored decision. That way a retried request gets the same answer, and the approved redemption is written to the log.
- **Snapshots** need a short exclusive pause. Without it, an in-flight transaction with a smaller `seq`
  could commit after the snapshot and be skipped forever.
