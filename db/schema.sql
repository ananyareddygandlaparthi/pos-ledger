-- =====================================================================
-- EVENT LOG: the single source of truth. Append-only, never updated.
-- event_id is chosen by the till; the PRIMARY KEY is what makes
-- duplicate uploads harmless, even across two app replicas.
-- seq is the order in which the ledger accepted events; rebuilds replay by seq.
-- =====================================================================
CREATE TABLE events (
    seq           BIGSERIAL UNIQUE NOT NULL,
    event_id      TEXT PRIMARY KEY,
    type          TEXT NOT NULL,
    store_id      INT,
    terminal_id   TEXT,
    occurred_at   TIMESTAMP,          -- store-local wall-clock time reported by the till
    business_date DATE,               -- date the event belongs to (for day_close: "close through" date)
    amount_minor  BIGINT,             -- money is always integer minor units (cents)
    ref_sale_id   TEXT,               -- returns / voids point at the sale they affect
    card_id       TEXT,
    account_id    TEXT,
    points        BIGINT,
    offline       BOOLEAN NOT NULL DEFAULT TRUE,
    payload       JSONB NOT NULL,     -- full original event (incl. line items) for audit
    content_hash  TEXT NOT NULL,      -- detects "same id, different content" (till id reuse)
    received_at   TIMESTAMPTZ NOT NULL DEFAULT now()  -- informational only, never used in calculations
);
CREATE INDEX events_ref_sale_idx ON events (ref_sale_id) WHERE ref_sale_id IS NOT NULL;
CREATE INDEX events_card_idx ON events (card_id) WHERE card_id IS NOT NULL;

-- =====================================================================
-- READ MODELS (projections). Derived from the log; can be truncated and
-- rebuilt at any time with POST /admin/rebuild.
-- =====================================================================
CREATE TABLE stores (
    store_id    INT PRIMARY KEY,
    last_closed DATE                  -- every business day <= last_closed is closed
);

CREATE TABLE sales (
    sale_id        TEXT PRIMARY KEY,
    store_id       INT NOT NULL,
    business_date  DATE NOT NULL,
    amount_minor   BIGINT NOT NULL,
    returned_minor BIGINT NOT NULL DEFAULT 0,
    voided         BOOLEAN NOT NULL DEFAULT FALSE
);

-- A day's "own" events: those that arrived before the day closed.
CREATE TABLE store_day_totals (
    store_id       INT NOT NULL,
    business_date  DATE NOT NULL,
    sales_minor    BIGINT NOT NULL DEFAULT 0,
    returns_minor  BIGINT NOT NULL DEFAULT 0,
    voids_minor    BIGINT NOT NULL DEFAULT 0,
    status         TEXT NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'CLOSED')),
    reported_minor BIGINT,            -- frozen total sent to finance at close
    PRIMARY KEY (store_id, business_date)
);

-- Outcome of every return/void that is attached to a known sale. Decided by
-- replaying that sale's events in occurred_at order, so it never depends on
-- arrival order.
CREATE TABLE sale_links (
    event_id TEXT PRIMARY KEY,
    sale_id  TEXT NOT NULL,
    type     TEXT NOT NULL,           -- return | void
    accepted BOOLEAN NOT NULL,
    reason   TEXT
);
CREATE INDEX sale_links_sale_idx ON sale_links (sale_id);

-- Late events for a closed day. Booked on the next open day, linked to the original day.
CREATE TABLE adjustments (
    source_event_id TEXT NOT NULL,
    kind            TEXT NOT NULL,    -- sale | return | void | return_reversal | void_reversal
    cause_seq       BIGINT NOT NULL,  -- log position that triggered it
    store_id        INT NOT NULL,
    booked_on       DATE NOT NULL,
    original_date   DATE NOT NULL,
    amount_minor    BIGINT NOT NULL,  -- signed effect on the original day's net
    PRIMARY KEY (source_event_id, kind, cause_seq)
);
CREATE INDEX adjustments_booked_idx   ON adjustments (store_id, booked_on);
CREATE INDEX adjustments_original_idx ON adjustments (store_id, original_date);

-- Returns / voids whose sale has not arrived yet.
CREATE TABLE parked_events (
    event_id   TEXT PRIMARY KEY,
    store_id   INT NOT NULL,
    waiting_on TEXT NOT NULL,
    type       TEXT NOT NULL,
    parked_seq BIGINT NOT NULL
);
CREATE INDEX parked_waiting_idx ON parked_events (waiting_on);

-- Events that are in the log but break a business rule (e.g. return > sale).
CREATE TABLE quarantine (
    event_id TEXT PRIMARY KEY,
    reason   TEXT NOT NULL
);

CREATE TABLE giftcards (
    card_id                TEXT PRIMARY KEY,
    issued_minor           BIGINT NOT NULL DEFAULT 0,
    redeemed_minor         BIGINT NOT NULL DEFAULT 0,
    offline_redeemed_minor BIGINT NOT NULL DEFAULT 0,
    online_redeemed_minor  BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE loyalty_accounts (
    account_id    TEXT PRIMARY KEY,
    earned_points BIGINT NOT NULL DEFAULT 0,
    burned_points BIGINT NOT NULL DEFAULT 0
);

-- =====================================================================
-- OPERATIONAL TABLES (not projections, not rebuilt)
-- =====================================================================
-- Decision record for live online gift-card authorisations, so a retried
-- request gets the same answer (declines are not money movements, so they
-- are not in the event log).
CREATE TABLE giftcard_auth (
    event_id            TEXT PRIMARY KEY,
    card_id             TEXT NOT NULL,
    amount_minor        BIGINT NOT NULL,
    approved            BOOLEAN NOT NULL,
    reason              TEXT,
    balance_after_minor BIGINT
);

-- Same event_id uploaded with different content: never silently dropped.
CREATE TABLE ingest_conflicts (
    event_id      TEXT NOT NULL,
    existing_hash TEXT NOT NULL,
    incoming_hash TEXT NOT NULL,
    PRIMARY KEY (event_id, incoming_hash)
);

-- Latest snapshot of the read models (Level 3: fast rebuild). The copied rows
-- live in snap_<table> tables created next to each projection.
CREATE TABLE snapshot_meta (
    id            INT PRIMARY KEY CHECK (id = 1),
    last_seq      BIGINT NOT NULL,
    totals_sha256 TEXT NOT NULL,
    taken_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Optional simulated clock (used by tests / harness). NULL = real time.
CREATE TABLE clock (
    id      INT PRIMARY KEY CHECK (id = 1),
    sim_now TIMESTAMP
);
INSERT INTO clock VALUES (1, NULL);

-- =====================================================================
-- SAFETY NET: the database itself refuses to change a closed day.
-- (TRUNCATE during a rebuild is statement-level and is allowed.)
-- =====================================================================
CREATE FUNCTION forbid_closed_day_change() RETURNS trigger AS $$
BEGIN
    IF OLD.status = 'CLOSED' THEN
        RAISE EXCEPTION 'store % business day % is closed and cannot change',
            OLD.store_id, OLD.business_date;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;
    END IF;
    RETURN NEW;
END
$$ LANGUAGE plpgsql;

CREATE TRIGGER closed_day_is_frozen
    BEFORE UPDATE OR DELETE ON store_day_totals
    FOR EACH ROW EXECUTE FUNCTION forbid_closed_day_change();
