"""Exactly-once ingest, ordering, parking."""
import random
from concurrent.futures import ThreadPoolExecutor

import httpx

from conftest import APP1, APP2, Ledger, ret, sale, void


def test_duplicate_counted_once(ledger):
    e = sale("e-101", 1250)
    ledger.send(e, e)           # duplicate inside one batch
    ledger.send(e)              # and again in a later upload
    assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 1250


def test_same_id_different_content_is_reported_not_dropped(ledger):
    ledger.send(sale("t1-1", 1000))
    result = ledger.send(sale("t1-1", 999))   # till reset reused the id
    assert len(result["conflicts"]) == 1
    assert ledger.get("/conflicts")[0]["event_id"] == "t1-1"


def test_void_before_sale(ledger):
    ledger.send(void("v-7", "s-40"))
    assert ledger.get("/parked")[0]["event_id"] == "v-7"
    ledger.send(sale("s-40", 800))
    day = ledger.day(12, "2026-11-23")
    assert day["own"]["net_minor"] == 0
    assert ledger.get("/parked") == []


def test_orphan_return_parked_then_resolved(ledger):
    ledger.send(sale("s-1", 500), ret("r-9", "s-55", 300, at="2026-11-23T10:00:00"))
    assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 500   # r-9 not counted yet
    ledger.send(sale("s-55", 1000, at="2026-11-23T09:00:00"))
    assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 500 + 1000 - 300
    assert ledger.get("/parked") == []


def test_partial_returns_and_over_return(ledger):
    ledger.send(sale("s-1", 1500), ret("r-1", "s-1", 300), ret("r-2", "s-1", 1000))
    ledger.send(ret("r-3", "s-1", 300))   # 300 + 1000 + 300 > 1500
    assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 200
    assert [q["reason"] for q in ledger.get("/quarantine")] == ["return_exceeds_sale"]


def test_void_of_partly_returned_sale_is_quarantined(ledger):
    ledger.send(sale("s-1", 1500), ret("r-1", "s-1", 300), void("v-1", "s-1"))
    assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 1200
    assert ledger.get("/quarantine")[0]["reason"] == "sale_has_returns"


def test_conflicting_return_and_void_decided_by_time_not_arrival(ledger):
    s = sale("s-1", 1000)
    r = ret("r-1", "s-1", 200, at="2026-11-23T11:00:00")
    v = void("v-1", "s-1", at="2026-11-23T12:00:00")     # void happened after the return
    outcomes = []
    for order in ([s, r, v], [s, v, r], [v, s, r], [r, v, s]):
        ledger.reset()
        for e in order:
            ledger.send(e)
        outcomes.append((ledger.day(12, "2026-11-23")["own"]["net_minor"],
                         ledger.get("/quarantine")))
    assert all(o == (800, [{"event_id": "v-1", "reason": "sale_has_returns"}]) for o in outcomes)


def test_over_return_decided_by_time_not_arrival(ledger):
    s = sale("s-1", 1000)
    early = ret("r-early", "s-1", 700, at="2026-11-23T11:00:00")
    late = ret("r-late", "s-1", 700, at="2026-11-23T15:00:00")
    for order in ([s, early, late], [s, late, early]):
        ledger.reset()
        for e in order:
            ledger.send(e)
        assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 300
        assert ledger.get("/quarantine") == [{"event_id": "r-late", "reason": "return_exceeds_sale"}]


def test_return_at_other_store_never_matches(ledger):
    ledger.send(sale("s-1", 1000, store=1), ret("r-1", "s-1", 100, store=2))
    assert ledger.get("/parked")[0]["event_id"] == "r-1"   # reported as stuck, not applied


def test_arrival_order_does_not_matter(ledger):
    events = [sale(f"s-{i}", 100 + i) for i in range(30)]
    events += [ret(f"r-{i}", f"s-{i}", 50) for i in range(0, 30, 3)]
    events += [void(f"v-{i}", f"s-{i}") for i in range(1, 30, 5)]

    results = []
    for seed in (1, 2, 3):
        ledger.reset()
        shuffled = events[:]
        random.Random(seed).shuffle(shuffled)
        for i in range(0, len(shuffled), 7):
            ledger.send(*shuffled[i:i + 7])
        results.append(ledger.get("/totals"))
    assert results[0] == results[1] == results[2]


def test_concurrent_identical_uploads_across_both_replicas(ledger):
    batch = [sale(f"c-{i}", 100) for i in range(200)]
    clients = [httpx.Client(base_url=APP1, timeout=60), httpx.Client(base_url=APP2, timeout=60)]

    def upload(i):
        return Ledger().send(*batch, client=clients[i % 2])

    with ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(upload, range(32)))

    assert sum(r["accepted"] for r in results) == 200          # each event applied once
    assert {r["replica"] for r in results} == {"app1", "app2"}
    assert ledger.day(12, "2026-11-23")["own"]["net_minor"] == 200 * 100


def test_concurrent_overlapping_batches_many_stores(ledger):
    events = [sale(f"m-{i}", 10 + i % 7, store=i % 9) for i in range(600)]
    expected = {}
    for e in events:
        expected[e["store_id"]] = expected.get(e["store_id"], 0) + e["amount_minor"]

    def upload(seed):
        rnd = random.Random(seed)
        picked = rnd.sample(events, 150)
        return Ledger(APP1 if seed % 2 else APP2).send(*picked)

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(upload, range(40)))
    Ledger().send(*events[:300])
    Ledger().send(*events[300:])   # make sure everything has arrived at least once

    totals = {r["store_id"]: r["own_net_minor"] for r in ledger.get("/totals")}
    assert totals == expected
