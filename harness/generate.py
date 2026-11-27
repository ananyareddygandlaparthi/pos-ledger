"""Data generator.

1. Builds a CLEAN history: every event once, all valid.
2. Computes the ANSWER KEY from the clean history (what the ledger must end up with).
3. Builds a MESSY delivery schedule: when each copy of each event reaches head office.
   - normal: 1-120 s after it happened
   - store outages: a store's events are held until the outage ends (1-6 h)
   - stragglers: some events arrive 6-48 h late
   - orphan returns: the sale is delayed until after its return arrives
   - duplicates: extra copies, some in the same upload, some hours later
"""
import random
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

MAX_LATENESS = timedelta(hours=48)


@dataclass
class Config:
    seed: int = 42
    target_events: int = 100_000
    stores: int = 30
    terminals_per_store: int = 4
    days: int = 3
    start: datetime = datetime(2026, 11, 23)
    dup_rate: float = 0.12
    orphan_rate: float = 0.03
    outages: int = 20
    straggler_rate: float = 0.02
    loyalty_accounts: int = 2000
    general_cards: int = 200
    general_card_balance: int = 1_000_000


@dataclass
class Dataset:
    deliveries: list = field(default_factory=list)   # (arrival datetime, event dict), sorted
    truth: dict = field(default_factory=dict)
    cards: dict = field(default_factory=dict)        # card_id -> issued amount
    stats: dict = field(default_factory=dict)


def _ts(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def generate(cfg: Config) -> Dataset:
    rnd = random.Random(cfg.seed)
    base = int(cfg.target_events / (1 + cfg.dup_rate))
    window = timedelta(days=cfg.days)
    occurred = {}          # event_id -> datetime
    events = []

    def terminal(store):
        return f"s{store}-t{rnd.randrange(cfg.terminals_per_store)}"

    def add(ev, when):
        ev["occurred_at"] = _ts(when)
        occurred[ev["event_id"]] = when
        events.append(ev)

    # ---- clean history ------------------------------------------------------
    n_returns = int(base * 0.06)
    n_voids = int(base * 0.02)
    n_loyalty = int(base * 0.10)
    n_card = int(base * 0.02)
    n_sales = base - n_returns - n_voids - n_loyalty - n_card

    sales = []
    for i in range(n_sales):
        store = rnd.randint(1, cfg.stores)
        when = cfg.start + timedelta(seconds=rnd.randrange(int(window.total_seconds())))
        ev = {"event_id": f"sale-{i:07d}", "type": "sale", "store_id": store,
              "terminal_id": terminal(store), "amount_minor": rnd.randint(50, 20_000),
              "lines": [{"sku": f"sku-{rnd.randrange(500)}", "qty": 1}]}
        add(ev, when)
        sales.append(ev)

    picked = rnd.sample(sales, n_returns + n_voids)
    returned_sales, voided_sales = picked[:n_returns], picked[n_returns:]
    returns = []
    for i, s in enumerate(returned_sales):
        when = occurred[s["event_id"]] + timedelta(minutes=rnd.randint(10, 20 * 60))
        ev = {"event_id": f"ret-{i:07d}", "type": "return", "store_id": s["store_id"],
              "terminal_id": terminal(s["store_id"]), "ref_sale_id": s["event_id"],
              "amount_minor": rnd.randint(1, s["amount_minor"])}
        add(ev, when)
        returns.append(ev)
    for i, s in enumerate(voided_sales):
        when = occurred[s["event_id"]] + timedelta(minutes=rnd.randint(1, 10))
        add({"event_id": f"void-{i:07d}", "type": "void", "store_id": s["store_id"],
             "terminal_id": terminal(s["store_id"]), "ref_sale_id": s["event_id"]}, when)

    for i in range(n_loyalty):
        store = rnd.randint(1, cfg.stores)
        when = cfg.start + timedelta(seconds=rnd.randrange(int(window.total_seconds())))
        kind = "earn" if rnd.random() < 0.7 else "burn"
        add({"event_id": f"loy-{i:07d}", "type": f"loyalty_{kind}", "store_id": store,
             "terminal_id": terminal(store), "account_id": f"L-{rnd.randrange(cfg.loyalty_accounts)}",
             "points": rnd.randint(10, 500)}, when)

    cards = {f"G-{i}": cfg.general_card_balance for i in range(cfg.general_cards)}
    for i in range(n_card):
        store = rnd.randint(1, cfg.stores)
        when = cfg.start + timedelta(seconds=rnd.randrange(int(window.total_seconds())))
        add({"event_id": f"gc-{i:07d}", "type": "giftcard_redeem", "store_id": store,
             "terminal_id": terminal(store), "card_id": f"G-{rnd.randrange(cfg.general_cards)}",
             "amount_minor": rnd.randint(100, 5000), "offline": True}, when)

    # ---- answer key -----------------------------------------------------------
    by_id = {e["event_id"]: e for e in events}
    day_totals = defaultdict(int)
    loyalty = defaultdict(int)
    card_spent = defaultdict(int)
    for e in events:
        day = e["occurred_at"][:10]
        if e["type"] == "sale":
            day_totals[f"{e['store_id']}|{day}"] += e["amount_minor"]
        elif e["type"] == "return":
            day_totals[f"{e['store_id']}|{day}"] -= e["amount_minor"]
        elif e["type"] == "void":
            s = by_id[e["ref_sale_id"]]
            day_totals[f"{s['store_id']}|{s['occurred_at'][:10]}"] -= s["amount_minor"]
        elif e["type"] == "loyalty_earn":
            loyalty[e["account_id"]] += e["points"]
        elif e["type"] == "loyalty_burn":
            loyalty[e["account_id"]] -= e["points"]
        elif e["type"] == "giftcard_redeem":
            card_spent[e["card_id"]] += e["amount_minor"]

    # ---- messy delivery schedule ------------------------------------------------
    arrival = {e["event_id"]: occurred[e["event_id"]] + timedelta(seconds=rnd.uniform(1, 120))
               for e in events}

    outages = []
    for _ in range(cfg.outages):
        store = rnd.randint(1, cfg.stores)
        begin = cfg.start + timedelta(seconds=rnd.randrange(int(window.total_seconds())))
        end = begin + timedelta(hours=rnd.uniform(1, 6))
        outages.append((store, begin, end))
    for e in events:
        for store, begin, end in outages:
            if e["store_id"] == store and begin <= occurred[e["event_id"]] < end:
                arrival[e["event_id"]] = max(arrival[e["event_id"]],
                                             end + timedelta(seconds=rnd.uniform(0, 300)))

    for e in rnd.sample(events, int(len(events) * cfg.straggler_rate)):
        arrival[e["event_id"]] = occurred[e["event_id"]] + timedelta(hours=rnd.uniform(6, 47))

    target_orphans = int(cfg.target_events * cfg.orphan_rate)
    already = [r for r in returns if arrival[r["ref_sale_id"]] > arrival[r["event_id"]]]
    candidates = [r for r in returns if arrival[r["ref_sale_id"]] <= arrival[r["event_id"]]]
    for r in rnd.sample(candidates, max(0, min(len(candidates), target_orphans - len(already)))):
        arrival[r["event_id"]] = occurred[r["event_id"]] + timedelta(seconds=rnd.uniform(1, 120))
        arrival[r["ref_sale_id"]] = arrival[r["event_id"]] + timedelta(seconds=rnd.uniform(60, 3600))

    for e in events:  # the PDF bound: never more than 48 h late
        arrival[e["event_id"]] = min(arrival[e["event_id"]], occurred[e["event_id"]] + MAX_LATENESS)

    deliveries = [(arrival[e["event_id"]], e) for e in events]
    for e in rnd.sample(events, int(cfg.target_events - len(events))):
        if rnd.random() < 0.3:
            copy_at = arrival[e["event_id"]]                       # same upload
        else:
            copy_at = min(arrival[e["event_id"]] + timedelta(hours=rnd.uniform(0, 3)),
                          occurred[e["event_id"]] + MAX_LATENESS)  # a retry later on
        deliveries.append((copy_at, e))
    deliveries.sort(key=lambda d: (d[0], d[1]["event_id"]))

    orphans = sum(1 for r in returns if arrival[r["ref_sale_id"]] > arrival[r["event_id"]])
    return Dataset(
        deliveries=deliveries,
        truth={"store_days": dict(day_totals), "loyalty": dict(loyalty),
               "cards": {c: cards[c] - card_spent[c] for c in cards}},
        cards=cards,
        stats={"unique_events": len(events), "deliveries": len(deliveries),
               "duplicates": len(deliveries) - len(events), "sales": n_sales,
               "returns": n_returns, "voids": n_voids, "orphan_returns": orphans,
               "outages": len(outages), "loyalty_events": n_loyalty, "card_redeems": n_card},
    )
