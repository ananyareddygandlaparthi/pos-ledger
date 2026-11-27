"""Day close, adjustments, the closed-day safety net, and deterministic rebuild."""
import random

import psycopg
import pytest

from conftest import DB_URL, ret, sale, void


def test_late_sale_becomes_adjustment_on_next_open_day(ledger):
    ledger.send(sale("s-1", 1000))
    ledger.clock("2026-11-24T02:00:00")                         # Monday closes
    monday = ledger.day(12, "2026-11-23")
    assert monday["status"] == "CLOSED" and monday["reported_total_minor"] == 1000

    ledger.send(sale("late", 450, at="2026-11-23T21:00:00"))   # arrives Tuesday
    monday = ledger.day(12, "2026-11-23")
    tuesday = ledger.day(12, "2026-11-24")
    assert monday["reported_total_minor"] == 1000               # frozen
    assert monday["own"]["net_minor"] == 1000
    assert monday["corrected_total_minor"] == 1450
    assert tuesday["booked_total_minor"] == 450
    assert tuesday["adjustments_booked_here"][0]["original_date"] == "2026-11-23"


def test_monday_correction_arriving_wednesday_goes_to_wednesday(ledger):
    ledger.send(sale("s1", 1000), sale("s2", 500), ret("r1", "s1", 200))
    ledger.clock("2026-11-24T02:00:00")
    ledger.send(sale("s3", 450, at="2026-11-23T21:00:00"),
                sale("s4", 2000, at="2026-11-24T10:00:00"))
    ledger.clock("2026-11-25T02:00:00")
    ledger.send(sale("s5", 300, at="2026-11-23T23:00:00"),
                ret("r6", "s4", 100, at="2026-11-24T20:00:00"),
                sale("s7", 1500, at="2026-11-25T10:00:00"))

    days = {r["business_date"]: r for r in ledger.get("/totals")}
    assert [days[d]["booked_total_minor"] for d in sorted(days)] == [1300, 2450, 1700]
    assert [days[d]["corrected_total_minor"] for d in sorted(days)] == [2050, 1900, 1500]
    assert days["2026-11-23"]["reported_total_minor"] == 1300
    assert days["2026-11-24"]["reported_total_minor"] == 2450
    assert sum(d["booked_total_minor"] for d in days.values()) == 5450
    assert sum(d["corrected_total_minor"] for d in days.values()) == 5450


def test_void_of_sale_on_closed_day_is_negative_adjustment(ledger):
    ledger.send(sale("s-1", 700))
    ledger.clock("2026-11-24T02:00:00")
    ledger.send(void("v-1", "s-1", at="2026-11-24T09:00:00"))
    monday = ledger.day(12, "2026-11-23")
    assert monday["reported_total_minor"] == 700
    assert monday["corrected_total_minor"] == 0
    assert ledger.day(12, "2026-11-24")["booked_total_minor"] == -700


def test_close_is_idempotent_across_replicas(ledger):
    ledger.send(sale("s-1", 100))
    first = ledger.post("/admin/close", {"store_id": 12, "through": "2026-11-23"})
    second = ledger.post("/admin/close", {"store_id": 12, "through": "2026-11-23"})
    assert first["closed"] is True and second["closed"] is False


def test_database_refuses_to_change_closed_day(ledger):
    ledger.send(sale("s-1", 100))
    ledger.clock("2026-11-24T02:00:00")
    with psycopg.connect(DB_URL) as conn:
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE store_day_totals SET sales_minor = 0 WHERE store_id = 12")


def test_snapshot_rebuild_matches_full_rebuild(ledger):
    rnd = random.Random(3)
    first = [sale(f"a-{i}", rnd.randint(1, 900), store=1 + i % 3) for i in range(60)]
    ledger.send(*first)
    ledger.clock("2026-11-24T02:00:00")
    snap = ledger.post("/admin/snapshot")
    # events after the snapshot: late ones (adjustments), returns of pre-snapshot sales, new day
    ledger.send(*[ret(f"r-{i}", f"a-{i}", 1, at="2026-11-24T09:00:00", store=1 + i % 3)
                  for i in range(0, 60, 4)],
                sale("late", 77, at="2026-11-23T22:00:00", store=2),
                sale("tue", 500, at="2026-11-24T10:00:00", store=3))

    full = ledger.post("/admin/rebuild")
    from_snap = ledger.post("/admin/rebuild?from_snapshot=true")
    assert from_snap["events_replayed"] == 17
    assert from_snap["snapshot_last_seq"] == snap["last_seq"]
    assert full["after"] == from_snap["after"]


def test_rebuild_gives_identical_hash(ledger):
    rnd = random.Random(7)
    events = []
    for i in range(400):
        day = 23 + rnd.randint(0, 2)
        events.append(sale(f"s-{i}", rnd.randint(1, 5000), at=f"2026-11-{day}T1{rnd.randint(0, 9)}:00:00",
                           store=rnd.randint(1, 5)))
    for i in range(0, 400, 9):
        s = events[i]
        events.append(ret(f"r-{i}", s["event_id"], 1, at=s["occurred_at"], store=s["store_id"]))
    for i in range(4, 400, 31):
        s = events[i]
        events.append(void(f"v-{i}", s["event_id"], at=s["occurred_at"], store=s["store_id"]))
    rnd.shuffle(events)

    clock_steps = iter(["2026-11-24T02:00:00", "2026-11-25T02:00:00", "2026-11-26T02:00:00"])
    for i in range(0, len(events), 50):
        ledger.send(*events[i:i + 50])
        if i % 150 == 100:
            ledger.clock(next(clock_steps, "2026-11-26T02:00:00"))

    result = ledger.post("/admin/rebuild")
    assert result["identical"], result
    assert result["before"]["totals_sha256"] == result["after"]["totals_sha256"]
