"""Appending to the event log with exactly-once semantics."""
from psycopg.types.json import Jsonb

INSERT_SQL = """
INSERT INTO events (event_id, type, store_id, terminal_id, occurred_at, business_date,
                    amount_minor, ref_sale_id, card_id, account_id, points, offline,
                    payload, content_hash)
SELECT event_id, type, store_id, terminal_id, occurred_at, business_date,
       amount_minor, ref_sale_id, card_id, account_id, points, offline,
       payload, content_hash
FROM jsonb_to_recordset(%s::jsonb) AS x(
    event_id text, type text, store_id int, terminal_id text, occurred_at timestamp,
    business_date date, amount_minor bigint, ref_sale_id text, card_id text,
    account_id text, points bigint, offline boolean, payload jsonb, content_hash text)
ON CONFLICT (event_id) DO NOTHING
RETURNING seq, event_id
"""


def dedupe_batch(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Drop repeats inside one upload. Same id + different content = conflict."""
    unique: dict[str, dict] = {}
    conflicts = []
    for row in rows:
        first = unique.get(row["event_id"])
        if first is None:
            unique[row["event_id"]] = row
        elif first["content_hash"] != row["content_hash"]:
            conflicts.append({"event_id": row["event_id"],
                              "existing_hash": first["content_hash"],
                              "incoming_hash": row["content_hash"]})
    return list(unique.values()), conflicts


def append(cur, rows: list[dict]) -> tuple[list[dict], list[str], list[dict]]:
    """Insert rows; the PRIMARY KEY silently skips ids we already have.

    Returns (new events as stored, in seq order), duplicate ids, conflicts).
    New events are re-read from the table so live ingest and a rebuild apply
    exactly the same values.
    """
    rows, conflicts = dedupe_batch(rows)
    cur.execute(INSERT_SQL, (Jsonb(rows),))
    inserted = cur.fetchall()
    new_ids = {r["event_id"] for r in inserted}

    new_events = []
    if inserted:
        cur.execute("SELECT * FROM events WHERE seq = ANY(%s) ORDER BY seq",
                    ([r["seq"] for r in inserted],))
        new_events = cur.fetchall()

    duplicate_rows = [r for r in rows if r["event_id"] not in new_ids]
    if duplicate_rows:
        cur.execute("SELECT event_id, content_hash FROM events WHERE event_id = ANY(%s)",
                    ([r["event_id"] for r in duplicate_rows],))
        stored = {r["event_id"]: r["content_hash"] for r in cur.fetchall()}
        for r in duplicate_rows:
            if stored.get(r["event_id"]) != r["content_hash"]:
                conflicts.append({"event_id": r["event_id"],
                                  "existing_hash": stored.get(r["event_id"]),
                                  "incoming_hash": r["content_hash"]})

    for c in conflicts:
        cur.execute(
            "INSERT INTO ingest_conflicts (event_id, existing_hash, incoming_hash) "
            "VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (c["event_id"], c["existing_hash"], c["incoming_hash"]))

    return new_events, [r["event_id"] for r in duplicate_rows], conflicts
