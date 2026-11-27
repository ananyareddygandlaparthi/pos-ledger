"""Integration tests run against the real stack started by `docker compose up`.

LB   = nginx (round-robins across both replicas)
APP1 / APP2 = each replica directly, to force cross-replica races.
"""
import os

import httpx
import pytest

LB = os.environ.get("LEDGER_URL", "http://localhost:8080")
APP1 = os.environ.get("APP1_URL", "http://localhost:8001")
APP2 = os.environ.get("APP2_URL", "http://localhost:8002")
DB_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://ledger:ledger@localhost:5433/ledger")

START = "2026-11-23T12:00:00"  # Monday noon, simulated


class Ledger:
    def __init__(self, base=LB):
        self.http = httpx.Client(base_url=base, timeout=60)

    def reset(self, now=START):
        self.http.post("/admin/reset", json={"now": now}).raise_for_status()

    def send(self, *events, client=None):
        r = (client or self.http).post("/events/batch", json={"events": list(events)})
        r.raise_for_status()
        return r.json()

    def clock(self, now):
        r = self.http.post("/admin/clock", json={"now": now})
        r.raise_for_status()
        return r.json()

    def day(self, store, day):
        return self.http.get(f"/stores/{store}/days/{day}").json()

    def get(self, path):
        r = self.http.get(path)
        r.raise_for_status()
        return r.json()

    def post(self, path, body=None):
        r = self.http.post(path, json=body)
        r.raise_for_status()
        return r.json()


@pytest.fixture
def ledger():
    led = Ledger()
    led.reset()
    return led


# ---- tiny event builders ------------------------------------------------------

def sale(eid, amount, at="2026-11-23T10:00:00", store=12):
    return {"event_id": eid, "type": "sale", "store_id": store, "occurred_at": at,
            "amount_minor": amount}


def ret(eid, sale_id, amount, at="2026-11-23T11:00:00", store=12):
    return {"event_id": eid, "type": "return", "store_id": store, "occurred_at": at,
            "amount_minor": amount, "ref_sale_id": sale_id}


def void(eid, sale_id, at="2026-11-23T11:00:00", store=12):
    return {"event_id": eid, "type": "void", "store_id": store, "occurred_at": at,
            "ref_sale_id": sale_id}


def redeem(eid, card, amount, store, at="2026-11-23T11:00:00"):
    return {"event_id": eid, "type": "giftcard_redeem", "store_id": store, "occurred_at": at,
            "amount_minor": amount, "card_id": card, "offline": True}


def loyalty(eid, kind, account, points, store, at="2026-11-23T11:00:00"):
    return {"event_id": eid, "type": f"loyalty_{kind}", "store_id": store, "occurred_at": at,
            "account_id": account, "points": points}
