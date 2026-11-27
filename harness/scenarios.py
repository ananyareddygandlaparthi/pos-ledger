"""Gift-card scenarios from the definition of done.

Offline: 40 cards, each redeemed "at the same time" at 2-5 stores that are offline.
Each offline till follows the rule it downloaded while online: approve at most
min(cached balance, L) per card for the whole outage. The customer tries to spend
everything the till will allow. Afterwards every store reconnects and uploads.

Online: many simultaneous online redemptions of one card across both replicas.
"""
import random
from concurrent.futures import ThreadPoolExecutor

from common import Api, Report


def offline_giftcards(api: Api, app_apis: list[Api], report: Report, seed: int = 99, cards: int = 40):
    rnd = random.Random(seed)
    balances = {f"H-{i}": rnd.randint(500, 8000) for i in range(cards)}
    for card_id, amount in balances.items():
        api.post("/admin/giftcards", {"card_id": card_id, "amount_minor": amount})

    rules = api.get("/giftcards/offline-rules")          # what each till downloads
    limit = rules["offline_limit_per_card_minor"]
    hard_limit = rules["worst_case_overspend_per_card_minor"]
    max_stores = rules["assumed_max_offline_stores_per_card"]

    uploads, plan = [], {}
    for card_id in balances:
        k = rnd.randint(2, 5)
        stores = rnd.sample(range(1, 31), k)
        cached = rules["balances"][card_id]
        approved = min(cached, limit)                      # the offline till's rule
        plan[card_id] = {"k": k, "balance": balances[card_id], "spent": approved * k}
        for store in stores:
            uploads.append([{"event_id": f"{card_id}-at-{store}", "type": "giftcard_redeem",
                             "store_id": store, "occurred_at": "2026-11-25T15:00:00",
                             "card_id": card_id, "amount_minor": approved, "offline": True}])

    rnd.shuffle(uploads)  # stores reconnect in any order, concurrently, via both replicas
    with ThreadPoolExecutor(max_workers=16) as pool:
        list(pool.map(lambda i: app_apis[i % 2].post("/events/batch", {"events": uploads[i]}),
                      range(len(uploads))))

    state = {c["card_id"]: c for c in api.get("/giftcards") if c["card_id"] in balances}
    flagged = {c["card_id"] for c in api.get("/giftcards/flagged")}
    frozen = set(api.get("/giftcards/offline-rules")["frozen"])

    wrong_amount, over_bound, over_hard, not_flagged, false_flag = [], [], [], [], []
    worst = 0
    for card_id, p in plan.items():
        expected_overspend = max(0, p["spent"] - p["balance"])
        got = state[card_id]["overspend_minor"]
        worst = max(worst, got)
        if got != expected_overspend:
            wrong_amount.append(card_id)
        if got > (p["k"] - 1) * min(limit, p["balance"]):
            over_bound.append(card_id)
        if p["k"] <= max_stores and got > hard_limit:
            over_hard.append(card_id)
        if got > 0 and not (card_id in flagged and card_id in frozen):
            not_flagged.append(card_id)
        if got == 0 and card_id in flagged:
            false_flag.append(card_id)

    overspent = sum(1 for c in plan if state[c]["overspend_minor"] > 0)
    report.check("gift cards: overspend recorded exactly", not wrong_amount, f"{len(wrong_amount)} wrong")
    report.check("gift cards: overspend <= (k-1)*min(L, balance) for every card", not over_bound,
                 f"L={limit}, worst seen={worst}")
    report.check(f"gift cards: overspend <= configured hard limit {hard_limit} (k <= {max_stores})",
                 not over_hard, f"{len(over_hard)} over")
    report.check("gift cards: every overspend flagged and frozen", not not_flagged,
                 f"{overspent}/{len(plan)} cards overspent, {len(not_flagged)} unflagged")
    report.check("gift cards: no false flags", not false_flag, f"{len(false_flag)} false")


def online_giftcard(api: Api, app_apis: list[Api], report: Report):
    api.post("/admin/giftcards", {"card_id": "ONLINE-1", "amount_minor": 10_000})

    def attempt(i):
        return app_apis[i % 2].post("/giftcards/ONLINE-1/redeem", {
            "event_id": f"online-{i}", "store_id": 1 + i % 5,
            "occurred_at": "2026-11-25T16:00:00", "amount_minor": 700})

    with ThreadPoolExecutor(max_workers=25) as pool:
        results = list(pool.map(attempt, range(50)))
    approved = sum(r["approved"] for r in results)
    balance = api.get("/giftcards/ONLINE-1")["balance_minor"]
    report.check("gift cards: 50 concurrent online redemptions never overspend",
                 approved == 14 and balance == 10_000 - 14 * 700,
                 f"approved={approved}, balance={balance}")
