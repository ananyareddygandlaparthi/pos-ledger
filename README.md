# POS Ledger: offline-first ledger with gift-card protection (Aptos P2)

A central, event-sourced ledger for 300 stores / 2,400 tills that upload buffered events after outages. It's built to handle:
- duplicates
- out-of-order and late (up to 48 h) events
- orphan returns
- day close with adjustments
- bounded offline gift-card overspend
- convergent loyalty
- byte-identical rebuilds

Design and reasoning: **[DESIGN.md](DESIGN.md)**.

## Run it

Requirements: Docker (with Compose v2). For tests and the harness you also need Python 3.11+.

```bash
docker compose up -d --build        # postgres + app1 + app2 + nginx
curl localhost:8080/health          # X-Replica header shows which replica answered
```

| Service | URL |
|---|---|
| Load balancer (use this) | http://localhost:8080 (interactive API docs: http://localhost:8080/docs) |
| Replica 1 / 2 (direct) | http://localhost:8001, http://localhost:8002 |
| Postgres | localhost:5433 (ledger / ledger) |

Reset everything (the schema is applied on the first start of the volume): `docker compose down -v`

## Tests and harness

```bash
python -m venv .venv && . .venv/bin/activate     # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt

pytest tests -q                                   # integration tests against the running stack
python harness/run_all.py                         # 100k events, all invariants, PASS/FAIL report
python harness/run_all.py --events 20000          # quicker run
python harness/run_all.py --chaos                 # also restarts replica app1 mid-run
```

What the harness does (`harness/`):
- **`generate.py`** builds a clean history and its **answer key**. Then it builds a messy delivery schedule:
  - 12% duplicates
  - 20 store outages of 1–6 h
  - 2% stragglers up to 48 h late
  - 3% orphan returns (the sale arrives after its return)
- **`run_all.py`** replays deliveries in simulated time (1-hour windows):
  - uploads go through nginx to both replicas, concurrently, with at-least-once retries;
  - the clock advances so 02:00 closes happen mid-stream;
  - it then checks every invariant and writes `harness/out/report.json`.
- **`probe.py`** writes 100-event probe batches while reading totals at 50 req/s. A total that isn't a multiple of 100 would mean a half-applied batch was visible.
- **`scenarios.py`** runs the gift-card scenarios:
  - 40 cards redeemed at 2–5 offline stores;
  - 50 concurrent online redemptions.

## API

| Method & path | Purpose |
|---|---|
| `POST /events/batch` | Upload `{"events":[...]}` (≤1000). Idempotent per `event_id`. |
| `GET /stores/{store}/days/{date}` | Own totals, adjustments, booked / corrected / reported totals |
| `GET /totals` | All store-days |
| `POST /giftcards/{card}/redeem` | Live online authorisation (exact; retry-safe by `event_id`) |
| `GET /giftcards/offline-rules` | What tills download: limit L, balances, frozen cards |
| `GET /giftcards`, `/giftcards/{card}`, `/giftcards/flagged` | Balances, overspend, flags |
| `GET /loyalty`, `/loyalty/{account}`, `/loyalty/flagged` | Balances, negative accounts |
| `GET /parked`, `/quarantine`, `/conflicts` | Waiting events, rule violations, id conflicts |
| `POST /admin/clock`, `/admin/close`, `/admin/snapshot`, `/admin/rebuild[?from_snapshot=true]`, `/admin/reset`; `GET /admin/hash` | Ops and test controls (`ALLOW_ADMIN=1`) |

Event example (money is always integer minor units):
```json
{"event_id":"s12-t3-000123","type":"sale","store_id":12,"terminal_id":"s12-t3",
 "occurred_at":"2026-11-23T21:00:00","amount_minor":450}
```
Other types:
- `return` / `void` need `ref_sale_id`; a return also needs `amount_minor`;
- `giftcard_redeem` needs `card_id`, `amount_minor` and `offline`;
- `loyalty_earn` / `loyalty_burn` need `account_id` and `points`.

## Configuration (docker-compose.yml)
| Variable | Default | Meaning |
|---|---|---|
| `OFFLINE_CARD_LIMIT_MINOR` | 2500 | L: max a store approves per card while offline |
| `MAX_OFFLINE_STORES_PER_CARD` | 5 | K: assumed max stores per card per outage; hard limit H = (K−1)·L |
| `STORE_TZ` | Asia/Kolkata | Time zone for the 02:00 close |
| `CLOSE_POLL_SECONDS` | 5 | How often each replica checks for due closes |

## Latest harness run

Command: `python harness/run_all.py --events 100000 --chaos`, on a laptop with Docker Desktop.

**Data:**
- 100,000 deliveries: 89,285 unique events and 10,715 duplicates.
- 3,000 orphan returns.
- 20 store outages.
- Replica `app1` was killed and restarted during ingest. nginx failed over, and the harness client needed **0 retries**.

**Results:**

| Check | Result |
|---|---|
| Store-day corrected totals vs answer key | 120/120 exact |
| Booked = corrected = truth (sum) | 671,574,243 = 671,574,243 = 671,574,243 |
| Closed days unchanged after close | 148 closes watched, 99 days corrected via adjustments |
| Parked / quarantined / id conflicts left | 0 / 0 / 0 |
| Loyalty balances | 1,975 accounts exact (423 negative, flagged) |
| Partly applied batch seen by readers | 0 in 7,450 reads at 50 req/s |
| Offline gift cards (40 cards, 2–5 stores) | 37 overspent, all flagged and frozen; worst 8,937 ≤ H = 10,000 |
| 50 concurrent online redemptions (balance 10,000, 700 each) | 14 approved, balance 200, never negative |
| Replay 500 old events | 0 accepted, hash unchanged |
| Drop + rebuild (108,524 events) | identical SHA-256, 67 s |
| Rebuild from snapshot (+36,820 tail events) | identical SHA-256, 27.5 s |

Ingest took 149 s, in simulated time with 1-hour windows. `harness/out/report.json` holds the details of each run.

## Known limits
- **Postgres is a single point of failure.** Writes stop if it's down (tills keep buffering; committed data is safe).
- **Offline gift-card limit is a hard cap only under the K-stores assumption.** Above K, the overspend is still detected and flagged.
- **One time zone for all stores;** no DST handling. The business day is the calendar date of `occurred_at`.
- **Returns must be at the same store as the sale.** Cross-store returns stay parked and are reported.
- **Return validation is amount-based.** Line items are stored, not checked.
- **A full rebuild is a single-threaded per-event replay.** Snapshots make routine rebuilds cheap: only the tail since the last snapshot is replayed. A from-scratch replay of 10M events was not benchmarked.
- **Loyalty points earned on a returned sale are not reversed.**
- **Admin endpoints are enabled in compose** for evaluation. There is no authentication.

## With another week
1. Scheduled snapshots, plus a set-based (SQL) replay so a from-scratch rebuild of 10M events is fast too.
2. Postgres HA (streaming replica + failover), then partitioning the log and sharding by store.
3. Escrow leases for gift cards: a hard cap without the K assumption, for high-value cards.
4. Per-store time zones and DST, and item-level return validation.
5. Till authentication (mTLS / signed batches), metrics and dashboards, and a Kafka buffer for reconnect storms.
