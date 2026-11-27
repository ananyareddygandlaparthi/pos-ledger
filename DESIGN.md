# Design: Offline-first POS Ledger (P2)

## 1. The hard core (named before coding)
1. **Exactly-once effects on at-least-once delivery, across two replicas.** Duplicates and retries must never double-count.
2. **Order independence.** Duplicated, shuffled, up to 48 h late, returns/voids before their sale. The final state must equal the in-order state.
3. **Closed days are immutable.** Late data becomes adjustments, and a rebuild must reproduce them exactly.
4. **Bounded offline gift-card overspend.** Stores can't coordinate while offline.
5. **Deterministic rebuild.** Read models are a pure function of the log, giving an identical SHA-256.

## 2. Assumptions
- Tills generate globally unique `event_id`s (install id + counter). Same id with different content is a *conflict*: recorded and reported, never silently dropped.
- `occurred_at` is store-local wall time. An event's business day is its calendar date. Day D closes at 02:00 on D+1. One time zone for all stores.
- Returns and voids reference a sale at the **same store**. A cross-store reference stays parked and is reported as stuck.
- A return counts on the day it happened (cash left the till). A void erases the sale on the sale's day.
- Returns are amount-based. Line items are kept in the payload for audit only.
- Offline redemptions are always accepted on upload: the goods have already left.

## 3. Components
```
 tills / harness ──► nginx (round robin, retries idempotent POSTs on failover)
                       │                    │
                 app1 (FastAPI)       app2 (FastAPI)     stateless; 2 workers each;
                       │                    │            each runs the 02:00 close loop
                       └────────► Postgres 16 ◄─────────┘
                          events (log, source of truth)
                          read models (rebuildable)
```

## 4. Data model
- **`events`**: append-only log. PK `event_id`, `seq` = acceptance order, full payload + content hash. `day_close` and `giftcard_issue` are events too.
- **Read models**:
  - `stores(last_closed)`
  - `sales`
  - `sale_links` (accepted/rejected decision per return/void)
  - `store_day_totals` (a day's *own* events, status, frozen `reported_minor`)
  - `adjustments` (booked_on, original_date, signed amount)
  - `parked_events`, `quarantine`
  - `giftcards`, `loyalty_accounts` (counters)
- **Operational, not rebuilt**: `giftcard_auth` (online decisions, for idempotent retries), `ingest_conflicts`, `clock` (simulated time for tests).
- **Money** is `BIGINT` minor units everywhere. Pydantic rejects non-integer amounts.

## 5. Consistency model
- **One transaction per batch.** Steps:
  1. Take a shared "rebuild barrier" lock.
  2. Take advisory locks on the batch's stores, in **sorted order** (no deadlock, no global lock).
  3. `INSERT … ON CONFLICT (event_id) DO NOTHING RETURNING`.
  4. Project **only the newly inserted** events, in `seq` order.
  5. Commit.

  The unique constraint is the dedupe authority, so it holds for any number of replicas.
- **Readers** use one REPEATABLE READ snapshot, so a half-applied batch is never visible.
- **Per-store serialisation:** `seq` is assigned under the store lock, so for every store, live apply order = `seq` order = rebuild order.
- **Gift-card and loyalty counters** are sums (commutative). They are applied in sorted key order to avoid row deadlocks.
- **Returns and voids are decided by time, not arrival.** On every change to a sale, `_settle_sale` replays all of that sale's returns/voids in `(occurred_at, event_id)` order:
  - a return is accepted if it fits the remaining amount and the sale isn't voided;
  - a void is accepted if the sale has no accepted returns;
  - then only the *difference* from earlier decisions is booked (reversals).

  So the final state is identical for every arrival order. A test found the arrival-order version wrong, which is why this exists.
- **Day close is a log event** (`close:{store}:{date}`, so it's idempotent across replicas).
  - It's taken under the store lock, so an upload for that store is strictly before or after it.
  - It marks days ≤ D CLOSED and freezes `reported_minor`.
  - Afterwards, any effect on a closed day is an **adjustment booked on `last_closed + 1`**, linked to the original day.
  - A **DB trigger** rejects any UPDATE/DELETE of a CLOSED row, so the rule is enforced twice.
- **Two views of a day:** **booked** = own + adjustments booked on it (what finance reports); **corrected** = own + adjustments that belong to it (what it really earned). Over all days both sum to the same money.

## 6. Gift cards
- **Online (exact).**
  1. Lock the card (advisory lock + row `FOR UPDATE`).
  2. Approve only if the balance covers the amount.
  3. If approved, append the redemption to the log with the till's event id. When the till later uploads the same event, it's deduped.
  4. The decision is stored, so a retry gets the same answer.
- **Offline (bounded).** While online, tills download balances and the rule. During an outage, a store approves at most **min(cached balance B, L)** per card in total.
  - With k stores offline at once: spent ≤ k·min(L,B), so **overspend ≤ (k−1)·min(L,B) ≤ (k−1)·L**.
  - A store can't know k while offline, so the hard limit **H = (K−1)·L** holds under the stated assumption that at most K stores redeem one card per outage (configurable: `OFFLINE_CARD_LIMIT_MINOR`, `MAX_OFFLINE_STORES_PER_CARD`).
  - Above K, the overspend is still detected exactly.
- **On upload,** a negative balance *is* the overspend. The card is flagged and frozen: online declines, and it's listed as frozen for tills.
- **Trade-off:** a smaller L means less risk but more friction (a big card works for only L while offline). The stricter alternative, escrow leases (pre-assigning balance slices to stores), was left out for its friction and complexity.

## 7. Loyalty
- Balance = Σ earned − Σ burned over deduped events. That's a PN-counter, so it converges for any arrival order.
- **Negative-balance policy (implemented):**
  - A negative balance is allowed, because the points were already spent offline.
  - The account is flagged (`/loyalty/flagged`).
  - Future earns pay the debt first, which is natural with sums.
- **Next step:** a live online-burn endpoint that refuses burns while the balance is negative (see §9). Until then, every burn arrives as an uploaded event and `online_burn_blocked` reports the rule per account.

## 8. Failure modes
| Failure | Handling |
|---|---|
| Duplicate / retry | PK on `event_id`, no effect |
| Replica dies mid-batch | Transaction rolls back. nginx retries on the other replica (safe: idempotent) |
| Replica dies after commit, before reply | Retry is all duplicates, so nothing happens |
| Replica comes back | Stateless: no catch-up needed |
| Two replicas close the same day | Fixed close event id + store lock, so it happens once |
| Close races an upload | Same store lock, so strictly ordered |
| Deadlock | Sorted lock order, plus retry on `DeadlockDetected` |
| Same id, different content | Recorded in `ingest_conflicts`, reported |
| Return > sale, double void | Quarantined with a reason, deterministically |
| Sale never arrives | Stays parked; `/parked` lists it |
| Postgres down | Single point of failure: writes stop, tills keep buffering, committed data is durable (WAL) |
| Rebuild during ingest | Rebuild takes the barrier exclusively |

## 9. Deliberately left out
- Postgres HA/failover and sharding by store.
- Till authentication.
- Per-store time zones and DST.
- Item-level return validation.
- Reversing loyalty points on returns.
- Escrow leases.
- A dashboard (FastAPI `/docs` is the UI).
- **Online loyalty burns and a policy-decision log.** The plan is `POST /loyalty/{id}/burn`, mirroring online gift-card authorisation, with decisions stored in `loyalty_auth`. "Which burn made the account negative" is deliberately not logged: it depends on arrival order and would break deterministic rebuilds.
- **A 10M-event benchmark of snapshot rebuilds.** Verified at 100k only.

## 10. Snapshots (fast rebuild)
`POST /admin/snapshot` copies every read model into `snap_*` tables and records `last_seq` and the totals hash. It runs under the **exclusive** barrier, so no write transaction is in flight. That guarantees:
- every event with `seq <= last_seq` is committed and projected;
- every later event will get a larger `seq`.

Without the pause, an event with a smaller `seq` could commit after the snapshot and be skipped forever.

`POST /admin/rebuild?from_snapshot=true` restores the copies, then replays only `seq > last_seq`. The harness checks that this gives the **same SHA-256** as a full replay. Rebuild cost becomes proportional to the events since the snapshot, not to the whole log.
