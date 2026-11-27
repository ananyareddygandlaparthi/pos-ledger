"""Full harness run. Start the stack first (`docker compose up -d`), then:

    python harness/run_all.py                    # 100k events, seed 42
    python harness/run_all.py --events 20000     # quicker
    python harness/run_all.py --chaos            # restart a replica mid-run

Phases:
  1. reset + issue gift cards
  2. generate clean history, answer key, messy delivery schedule
  3. replay deliveries in simulated time (hour windows). Uploads go through nginx
     to both replicas, concurrently. The clock is advanced after every window,
     so 02:00 day closes happen mid-stream and late events become adjustments.
     Meanwhile the probe reads totals at 50 rps.
  4. check every invariant against the answer key
  5. gift-card scenarios, duplicate replay, drop-and-rebuild hash
"""
import argparse
import json
import random
import subprocess
import sys
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from common import Api, Report
from generate import Config, generate
from probe import PROBE_STORE, Probe
import scenarios

OUT = Path(__file__).parent / "out"


def batches_for_window(deliveries, max_size=500):
    """Each terminal uploads what it has buffered: one batch per terminal per window."""
    by_terminal = defaultdict(list)
    for _, ev in deliveries:
        by_terminal[ev["terminal_id"]].append(ev)
    for events in by_terminal.values():
        for i in range(0, len(events), max_size):
            yield events[i:i + max_size]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--app-urls", default="http://localhost:8001,http://localhost:8002")
    ap.add_argument("--events", type=int, default=100_000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--window-minutes", type=int, default=60)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--rps", type=float, default=50)
    ap.add_argument("--chaos", action="store_true", help="docker restart app1 mid-run")
    ap.add_argument("--chaos-container", default="pos-ledger-app1-1")
    args = ap.parse_args()

    api = Api(args.url)
    admin = Api(args.url, timeout=1800)   # rebuilds can take minutes; never retried
    app_apis = [Api(u) for u in args.app_urls.split(",")]
    report = Report()
    api.wait_healthy()

    cfg = Config(seed=args.seed, target_events=args.events)
    print(f"Generating {args.events} deliveries (seed {args.seed}) ...", flush=True)
    data = generate(cfg)
    print("  " + json.dumps(data.stats), flush=True)

    api.post("/admin/reset", {"now": cfg.start.isoformat()})
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(lambda c: api.post("/admin/giftcards", {"card_id": c[0], "amount_minor": c[1]}),
                      data.cards.items()))

    # ---- phase 3: replay in simulated time ------------------------------------------
    probe = Probe(args.url, args.rps)
    probe.start()
    window = timedelta(minutes=args.window_minutes)
    clock = cfg.start
    i, n = 0, len(data.deliveries)
    seen_closed = {}          # (store, day) -> (reported, own) captured right after closing
    chaos_at = n // 3 if args.chaos else None
    chaos_proc = None
    snapshot_at, snapshot = (2 * n) // 3, None
    last_tenth = 0
    started = time.perf_counter()

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        while i < n:
            clock += window
            j = i
            while j < n and data.deliveries[j][0] < clock:
                j += 1
            if chaos_at is not None and chaos_proc is None and j >= chaos_at:
                print(f"  CHAOS: restarting {args.chaos_container} while uploads continue", flush=True)
                chaos_proc = subprocess.Popen(["docker", "restart", "-t", "0", args.chaos_container],
                                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if snapshot is None and i >= snapshot_at:
                snapshot = admin.call("POST", "/admin/snapshot", attempts=1)
                print(f"  snapshot taken at seq {snapshot['last_seq']} in {snapshot['seconds']}s", flush=True)
            batches = list(batches_for_window(data.deliveries[i:j]))
            list(pool.map(lambda b: api.post("/events/batch", {"events": b}), batches))
            i = j
            closed = api.post("/admin/clock", {"now": clock.isoformat()})["closed"]
            if closed:
                for row in api.get("/totals"):
                    key = (row["store_id"], row["business_date"])
                    if row["status"] == "CLOSED" and key not in seen_closed:
                        seen_closed[key] = (row["reported_total_minor"], row["own_net_minor"])
            if i * 10 // n > last_tenth:
                last_tenth = i * 10 // n
                print(f"  uploaded {i}/{n} deliveries, sim clock {clock}", flush=True)

    # close everything that can be closed, so all late events are adjustments by now
    end_clock = clock + timedelta(days=3)
    api.post("/admin/clock", {"now": end_clock.replace(hour=2, minute=0).isoformat()})
    ingest_seconds = time.perf_counter() - started
    probe.finish()
    if chaos_proc is not None:
        output = chaos_proc.communicate(timeout=120)[0].decode(errors="replace").strip()
        report.check("chaos: replica restarted (kill, no grace period) during ingest",
                     chaos_proc.returncode == 0, output or f"exit {chaos_proc.returncode}")

    # ---- phase 4: invariants ------------------------------------------------------------
    print(f"\nIngest done in {ingest_seconds:.1f}s. Checking invariants ...", flush=True)
    totals = [r for r in api.get("/totals") if r["store_id"] != PROBE_STORE]
    actual = {f"{r['store_id']}|{r['business_date']}": r for r in totals}
    truth = data.truth["store_days"]

    wrong = [k for k in set(truth) | set(actual)
             if truth.get(k, 0) != (actual[k]["corrected_total_minor"] if k in actual else 0)]
    report.check("every store-day total matches the answer key", not wrong,
                 f"{len(truth)} store-days, {len(wrong)} wrong")

    booked = sum(r["booked_total_minor"] for r in totals)
    corrected = sum(r["corrected_total_minor"] for r in totals)
    report.check("money adds up: booked = corrected = truth", booked == corrected == sum(truth.values()),
                 f"booked={booked} corrected={corrected} truth={sum(truth.values())}")

    changed = [k for k, (reported, own) in seen_closed.items()
               if (actual[f"{k[0]}|{k[1]}"]["reported_total_minor"],
                   actual[f"{k[0]}|{k[1]}"]["own_net_minor"]) != (reported, own)]
    adjusted_days = sum(1 for r in totals if r["corrected_total_minor"] != r["own_net_minor"])
    report.check("closed days never changed; late events only as adjustments", not changed,
                 f"{len(seen_closed)} closes watched, {adjusted_days} days have adjustments")

    report.check("no parked events left (every orphan resolved)", api.get("/parked") == [],
                 f"{data.stats['orphan_returns']} orphan returns generated")
    report.check("nothing quarantined, no id conflicts",
                 api.get("/quarantine") == [] and api.get("/conflicts") == [])

    loyalty = {a["account_id"]: a["balance_points"] for a in api.get("/loyalty")}
    report.check("loyalty balances converge to the answer key", loyalty == data.truth["loyalty"],
                 f"{len(loyalty)} accounts, {sum(1 for v in loyalty.values() if v < 0)} negative")

    cards = {c["card_id"]: c["balance_minor"] for c in api.get("/giftcards") if c["card_id"].startswith("G-")}
    report.check("general gift-card balances match", cards == data.truth["cards"])

    report.check(f"no partly applied batch seen by {probe.reads} reads",
                 not probe.violations and probe.reads > 0,
                 f"{probe.achieved_rps:.0f} reads/s, {probe.batches_sent} probe batches")

    # ---- phase 5: scenarios, replay, rebuild ------------------------------------------
    scenarios.offline_giftcards(api, app_apis, report)
    scenarios.online_giftcard(api, app_apis, report)

    before = api.get("/admin/hash")
    replay = random.Random(args.seed).sample([ev for _, ev in data.deliveries], 500)
    accepted = sum(app_apis[k % 2].post("/events/batch", {"events": replay[k * 50:(k + 1) * 50]})["accepted"]
                   for k in range(10))
    after = api.get("/admin/hash")
    report.check("replaying 500 old events changes nothing",
                 accepted == 0 and before["all_projections_sha256"] == after["all_projections_sha256"],
                 f"accepted={accepted}")

    rebuilt = admin.call("POST", "/admin/rebuild", attempts=1)
    report.check("drop + rebuild gives identical SHA-256 over the totals",
                 rebuilt["identical"] and rebuilt["before"]["totals_sha256"] == rebuilt["after"]["totals_sha256"],
                 f"{rebuilt['events_replayed']} events in {rebuilt['seconds']}s, "
                 f"sha256={rebuilt['after']['totals_sha256'][:16]}...")

    if snapshot is not None:
        fast = admin.call("POST", "/admin/rebuild?from_snapshot=true", attempts=1)
        report.check("rebuild from snapshot + tail gives the same SHA-256",
                     fast["after"] == rebuilt["after"],
                     f"replayed {fast['events_replayed']} events after seq {fast['snapshot_last_seq']} "
                     f"in {fast['seconds']}s vs {rebuilt['seconds']}s full")

    OUT.mkdir(exist_ok=True)
    (OUT / "report.json").write_text(json.dumps({
        "stats": data.stats, "ingest_seconds": round(ingest_seconds, 1),
        "client_retries": api.retries_used, "checks": report.checks}, indent=2))
    print(f"\n{'ALL CHECKS PASSED' if report.ok else 'SOME CHECKS FAILED'} "
          f"(client retries: {api.retries_used}); report: harness/out/report.json")
    sys.exit(0 if report.ok else 1)


if __name__ == "__main__":
    main()
