-- Spec section 3.1. Columns beyond the spec's sketch are constraints only.

CREATE TABLE events (
    id          TEXT PRIMARY KEY,
    device_id   TEXT NOT NULL,
    device_seq  INTEGER NOT NULL,
    location_id TEXT,
    created_at  TEXT NOT NULL,
    type        TEXT NOT NULL,
    account_id  TEXT,
    amount      INTEGER NOT NULL DEFAULT 0,
    payload     TEXT NOT NULL,   -- JSON as created or received (see the PIN scrub in 2.4)
    server_seq  INTEGER,         -- NULL until seen in a pull
    UNIQUE (device_id, device_seq)
);
CREATE INDEX events_account ON events (account_id);
-- Finds the voids of a target, so a void can arrive before or after it.
CREATE INDEX events_void_target ON events (json_extract(payload, '$.target_id'))
    WHERE type = 'void';
-- "Accounts used most recently on this till" for the picker.
CREATE INDEX events_device_account ON events (device_id, account_id, device_seq);

-- Values are JSON. Keys: see till/meta.py.
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- The catalogue and settings: replaced as a whole from GET /v1/snapshot.
CREATE TABLE locations (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE products (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    price_cents INTEGER NOT NULL,
    category    TEXT NOT NULL,
    sort        INTEGER NOT NULL,
    active      INTEGER NOT NULL
);

CREATE TABLE product_barcodes (
    barcode    TEXT PRIMARY KEY,
    product_id TEXT NOT NULL
);

-- No rows for a product: it is sold everywhere.
CREATE TABLE product_locations (
    product_id  TEXT NOT NULL,
    location_id TEXT NOT NULL,
    PRIMARY KEY (product_id, location_id)
);

-- Values are JSON. Keys: topup_presets_cents, bank.
CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Projections per 2.4, rebuildable from events alone.
CREATE TABLE accounts (
    account_id    TEXT PRIMARY KEY,
    name          TEXT,                         -- NULL: no account_created yet
    active        INTEGER NOT NULL DEFAULT 1,
    balance_cents INTEGER NOT NULL DEFAULT 0,
    pin_hash      TEXT
);
CREATE INDEX accounts_name ON accounts (name);

CREATE TABLE voided (
    target_id TEXT PRIMARY KEY
);

-- Username clash (2.4): the smallest account_id keeps the name, the others are
-- shown as name#2, name#3, ... Computed on read, so it can never go stale.
CREATE VIEW accounts_shown AS
SELECT
    account_id,
    name,
    CASE
        WHEN name IS NULL THEN NULL
        WHEN row_number() OVER same_name = 1 THEN name
        ELSE name || '#' || row_number() OVER same_name
    END AS shown_name,
    active,
    balance_cents,
    pin_hash IS NOT NULL AS has_pin
FROM accounts
WINDOW same_name AS (PARTITION BY name ORDER BY account_id);

-- Local only: never synced, not rebuilt from events (spec 5.3).
CREATE TABLE pin_attempts (
    account_id   TEXT PRIMARY KEY,
    failed_count INTEGER NOT NULL,
    locked_until REAL NOT NULL      -- Unix seconds; 0 when not locked
);
