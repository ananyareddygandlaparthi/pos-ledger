# POS Ledger: offline-first ledger with gift-card protection (Aptos P2)

A central, event-sourced ledger for 300 stores / 2,400 tills that upload buffered events after outages. It's built to handle:
- duplicates
- out-of-order and late (up to 48 h) events
- orphan returns
- day close with adjustments
- bounded offline gift-card overspend
- convergent loyalty
- byte-identical rebuilds

Design and reasoning: **[DESIGN.md](DESIGN.md)**. Architecture diagram: [docs/architecture.svg](docs/architecture.svg) (also as [PDF](docs/architecture.pdf)). Pre-coding analysis: [docs/initial-analysis.md](docs/initial-analysis.md).

## Run it

Requirements: Docker (with Compose v2). For tests and the harness you also need Python 3.11+.

```bash
docker compose up -d --build        # postgres + app1 + app2 + nginx
curl localhost:8080/health          # X-Replica header shows which replica answered
```
On Windows PowerShell, use `curl.exe localhost:8080/health`, or open http://localhost:8080/health in a browser.

### Ports: what runs where
| Port | What it is | Open in a browser? |
|---|---|---|
| **8080** | nginx load balancer: **use this one.** It spreads requests over both replicas. | Yes |
| 8001 | Replica app1 directly (same API) | Yes |
| 8002 | Replica app2 directly (same API) | Yes |
| 5433 | Postgres (user / password / database: `ledger`) | No; use a DB client, or `docker compose exec db psql -U ledger` |

8001 and 8002 are there so the tests can send the same request to both replicas at the same time,
and so you can see that either replica answers (`X-Replica` response header).

### Useful pages (port 8080)
| URL | Shows |
|---|---|
| http://localhost:8080/docs | **Interactive API docs:** every endpoint, with "Try it out" to send requests |
| http://localhost:8080/health | Which replica answered |
| http://localhost:8080/totals | Every store-day: status, booked / corrected / reported totals |
| http://localhost:8080/stores/12/days/2026-11-23 | One store-day in detail, including its adjustments |
| http://localhost:8080/giftcards/flagged | Gift cards that were overspent offline (flagged and frozen) |
| http://localhost:8080/giftcards/offline-rules | What tills download: offline limit L, worst case, frozen cards |
| http://localhost:8080/loyalty/flagged | Loyalty accounts with a negative balance |
| http://localhost:8080/parked | Returns/voids still waiting for their sale |
| http://localhost:8080/quarantine | Events that broke a rule (e.g. return > sale) |
| http://localhost:8080/admin/hash | SHA-256 of the read models (compare before/after a rebuild) |

The pages are empty on a fresh start. Run the harness first to fill them with data: it leaves
stores 1–30 with business days 2026-11-23 to 2026-11-25. (The tests wipe the database before each
test, so after `pytest` only the last test's data is left.)

Reset everything (the schema is applied on the first start of the volume): `docker compose down -v`

## Tests and harness

```bash
# macOS / Linux
python3 -m venv .venv
. .venv/bin/activate
```
```powershell
# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1   # if blocked: Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```
```bash
pip install -r requirements-dev.txt
pytest tests -q                                   # expect: 25 passed
python harness/run_all.py --events 20000          # quicker run, expect: ALL CHECKS PASSED
python harness/run_all.py                         # full 100k events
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
- **Snapshots are verified at 100k events, not at 10 million.** At 100k, a snapshot rebuild gives the same SHA-256 as a full replay (27.5 s vs 67 s). A full replay runs at roughly 1,600 events/s, so rebuilding 10M from scratch would take about 1.5–2 h. That was not measured.
- **There is no live online loyalty-burn endpoint yet.** Every burn arrives as an uploaded event. So "refuse online burns while the balance is negative" is reported per account (`online_burn_blocked`) but nothing can refuse yet. The rest of the policy is in place (see Level status).
- **Loyalty points earned on a returned sale are not reversed.**
- **Admin endpoints are enabled in compose** for evaluation. There is no authentication.

## Level status
- **Level 1:** complete.
- **Level 2:** complete.
- **Level 3, loyalty: done.**
  - Balances converge in any arrival order (PN-counter: earned − burned over deduped events).
  - Negative-balance policy:
    - a negative balance is allowed (the points were already spent offline);
    - the account is flagged (`/loyalty/flagged`);
    - the debt is repaid by future earns.
  - Verified by tests (the PDF's 500 − 300 − 300 = −100 in every order) and by the harness (1,975 accounts exact, 423 negative and flagged).
  - Next week: a live online-burn endpoint that refuses burns while negative, with a decision log.
- **Level 3, snapshots:** implemented. At 100k events, a snapshot rebuild gives the same SHA-256 as a full replay. 10M events not benchmarked due to lack of time.

## With another week
1. **Refuse online loyalty burns while negative, and log the decisions.**
   - Add `POST /loyalty/{account}/burn` for live redemptions, mirroring the online gift-card flow:
     1. take a per-account lock;
     2. decline when the balance is negative (`balance_negative`) or too low (`insufficient_points`);
     3. if approved, append a `loyalty_burn` event (deduped if the till uploads it later);
     4. store every decision in a `loyalty_auth` table.
   - That table becomes the policy log (`GET /loyalty/{account}/policy-log`).
   - Not planned: logging "which burn made the account negative". It depends on arrival order and would break the identical-rebuild guarantee.
   - Tests:
     - the PDF case, then a decline;
     - debt repaid by an earn, then an approval;
     - 40 concurrent burns across both replicas never going below 0;
     - retries get the same answer.
2. **Benchmark snapshots at 10 million events (not done yet).** The plan is a new script, `harness/bench_snapshot.py`, that would:
   1. bulk-load 10M log rows with SQL `generate_series` (a rebuild reads only the log, so loading it directly is fair);
   2. time a full replay, then take a snapshot;
   3. ingest a 20k tail through the API and record the live hash;
   4. time `rebuild?from_snapshot=true`, which must reproduce that hash.
3. **Make from-scratch rebuilds fast too.** Use a set-based (SQL) replay for the order-independent parts (sales totals, counters), and schedule snapshots.
4. **Postgres HA** (streaming replica + failover), then partitioning the log and sharding by store.
5. **Escrow leases for gift cards:** a hard cap without the K assumption, for high-value cards.
6. **Per-store time zones and DST, and item-level return validation.**
7. **Operations:** till authentication (mTLS / signed batches), metrics and dashboards, and a Kafka buffer for reconnect storms.
