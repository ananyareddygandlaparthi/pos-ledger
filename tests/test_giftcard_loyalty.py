"""Gift cards (online exact, offline bounded + flagged) and loyalty convergence."""
import random
from concurrent.futures import ThreadPoolExecutor

from conftest import APP1, APP2, Ledger, loyalty, redeem


def online(led, eid, card, amount, store=1):
    return led.post(f"/giftcards/{card}/redeem", {
        "event_id": eid, "store_id": store, "occurred_at": "2026-11-23T12:00:00",
        "amount_minor": amount})


def test_two_concurrent_online_redemptions_exactly_one_wins(ledger):
    ledger.post("/admin/giftcards", {"card_id": "GC-1", "amount_minor": 3000})
    leds = [Ledger(APP1), Ledger(APP2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: online(leds[i], f"on-{i}", "GC-1", 2000), [0, 1]))
    assert sorted(r["approved"] for r in results) == [False, True]
    assert ledger.get("/giftcards/GC-1")["balance_minor"] == 1000


def test_many_concurrent_online_redemptions_never_overspend(ledger):
    ledger.post("/admin/giftcards", {"card_id": "GC-2", "amount_minor": 10_000})
    leds = [Ledger(APP1), Ledger(APP2)]
    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(lambda i: online(leds[i % 2], f"m-{i}", "GC-2", 700), range(40)))
    assert sum(r["approved"] for r in results) == 14             # 14 * 700 = 9800 <= 10000
    assert ledger.get("/giftcards/GC-2")["balance_minor"] == 200


def test_online_retry_returns_same_decision(ledger):
    ledger.post("/admin/giftcards", {"card_id": "GC-3", "amount_minor": 1000})
    first = online(ledger, "k-77", "GC-3", 800)
    again = online(ledger, "k-77", "GC-3", 800)
    assert first == again and first["approved"]
    assert ledger.get("/giftcards/GC-3")["balance_minor"] == 200


def test_online_redemption_later_uploaded_in_batch_is_not_double_counted(ledger):
    ledger.post("/admin/giftcards", {"card_id": "GC-4", "amount_minor": 1000})
    online(ledger, "x-1", "GC-4", 400)
    ledger.send({**redeem("x-1", "GC-4", 400, store=1), "occurred_at": "2026-11-23T12:00:00",
                 "offline": False})
    assert ledger.get("/giftcards/GC-4")["balance_minor"] == 600


def test_offline_overspend_is_flagged(ledger):
    # PDF example: balance $30, offline limit $25, stores X and Y each spend $25.
    ledger.post("/admin/giftcards", {"card_id": "GC-5", "amount_minor": 3000})
    ledger.send(redeem("x", "GC-5", 2500, store=1))
    ledger.send(redeem("y", "GC-5", 2500, store=2))
    card = ledger.get("/giftcards/GC-5")
    assert card["overspend_minor"] == 2000 and card["flagged"]
    assert card["redeemed_at_stores"] == [1, 2]
    assert [c["card_id"] for c in ledger.get("/giftcards/flagged")] == ["GC-5"]
    rules = ledger.get("/giftcards/offline-rules")
    assert "GC-5" in rules["frozen"]
    assert card["overspend_minor"] <= rules["worst_case_overspend_per_card_minor"]
    # once frozen, online use is declined
    assert online(ledger, "after", "GC-5", 1)["reason"] == "card_frozen_overspent"


def test_loyalty_converges_regardless_of_order(ledger):
    events = [loyalty("earn", "earn", "L-1", 500, store=1),
              loyalty("bx", "burn", "L-1", 300, store=1),
              loyalty("by", "burn", "L-1", 300, store=2)]
    balances = []
    for seed in range(4):
        ledger.reset()
        order = events[:]
        random.Random(seed).shuffle(order)
        for e in order:
            ledger.send(e)
        balances.append(ledger.get("/loyalty/L-1"))
    assert all(b["balance_points"] == -100 for b in balances)
    assert balances[0]["negative"] and balances[0]["online_burn_blocked"]
