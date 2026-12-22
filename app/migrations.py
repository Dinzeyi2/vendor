"""Versioned Postgres migrations, applied in order at startup.

Applied versions are recorded in schema_migrations. Everything runs in one transaction under
an advisory lock, so concurrent instances cannot apply a migration twice. Migration 1 uses
IF NOT EXISTS because it describes tables that existed before migrations were tracked.
Never edit an applied migration; add a new one.
"""
from __future__ import annotations

from typing import List, Tuple

V1_ACCOUNTS_KEYS_USAGE = """
CREATE TABLE IF NOT EXISTS customers (
    id          TEXT PRIMARY KEY,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Keys are never deleted: revocation sets revoked_at, so usage history keeps its key.
CREATE TABLE IF NOT EXISTS api_keys (
    id            UUID PRIMARY KEY,
    customer_id   TEXT NOT NULL REFERENCES customers(id),
    name          TEXT NOT NULL,
    prefix        TEXT NOT NULL,
    key_hash      BYTEA NOT NULL UNIQUE,          -- SHA-256 of the secret; the secret is never stored
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at  TIMESTAMPTZ,
    revoked_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS api_keys_customer_idx ON api_keys (customer_id, created_at DESC);

-- One row per POST /v1/execute made with a customer key. No inputs, outputs or secrets.
CREATE TABLE IF NOT EXISTS usage_requests (
    id           UUID PRIMARY KEY,
    customer_id  TEXT NOT NULL REFERENCES customers(id),
    key_id       UUID NOT NULL REFERENCES api_keys(id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    task_count   INTEGER NOT NULL,
    ok_count     INTEGER NOT NULL,
    error_count  INTEGER NOT NULL,
    duration_ms  DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_requests_customer_idx ON usage_requests (customer_id, created_at DESC);

-- One row per task inside a request: operation name and outcome only.
CREATE TABLE IF NOT EXISTS usage_operations (
    id           BIGSERIAL PRIMARY KEY,
    request_id   UUID NOT NULL REFERENCES usage_requests(id),
    customer_id  TEXT NOT NULL REFERENCES customers(id),
    key_id       UUID NOT NULL REFERENCES api_keys(id),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    operation    TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('ok', 'error')),
    error_type   TEXT,
    duration_ms  DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_operations_customer_idx ON usage_operations (customer_id, created_at DESC);
CREATE INDEX IF NOT EXISTS usage_operations_request_idx ON usage_operations (request_id);
"""

V2_PREPAID_CREDITS = """
-- One balance per customer, shared by all of its keys. Never negative.
CREATE TABLE credit_accounts (
    customer_id  TEXT PRIMARY KEY REFERENCES customers(id),
    balance      BIGINT NOT NULL DEFAULT 0 CHECK (balance >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO credit_accounts (customer_id) SELECT id FROM customers;

-- Running API processes; reservations held by a process that stops heartbeating are released.
CREATE TABLE api_instances (
    id            UUID PRIMARY KEY,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    heartbeat_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Credits held for one /v1/execute batch. Settled to `started` operations; the rest is released.
CREATE TABLE credit_reservations (
    id           UUID PRIMARY KEY,
    customer_id  TEXT NOT NULL REFERENCES customers(id),
    key_id       UUID NOT NULL REFERENCES api_keys(id),
    instance_id  UUID NOT NULL REFERENCES api_instances(id),
    amount       INTEGER NOT NULL CHECK (amount > 0),
    started      INTEGER NOT NULL DEFAULT 0 CHECK (started >= 0 AND started <= amount),
    charged      INTEGER CHECK (charged >= 0 AND charged <= amount),
    status       TEXT NOT NULL DEFAULT 'held' CHECK (status IN ('held', 'settled', 'released')),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    settled_at   TIMESTAMPTZ
);
CREATE INDEX credit_reservations_held_idx ON credit_reservations (instance_id, expires_at) WHERE status = 'held';

-- A Stripe Checkout purchase. Pack, credits and price are fixed when the session is created.
CREATE TABLE credit_purchases (
    id                 UUID PRIMARY KEY,
    customer_id        TEXT NOT NULL REFERENCES customers(id),
    pack_id            TEXT NOT NULL,
    credits            INTEGER NOT NULL CHECK (credits > 0),
    stripe_price_id    TEXT NOT NULL,
    stripe_session_id  TEXT UNIQUE,
    livemode           BOOLEAN NOT NULL,
    status             TEXT NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending', 'paid', 'expired', 'failed')),
    amount_total       BIGINT,
    currency           TEXT,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at            TIMESTAMPTZ
);
CREATE INDEX credit_purchases_customer_idx ON credit_purchases (customer_id, created_at DESC);

-- Every balance change. balance = sum(delta) per customer.
CREATE TABLE credit_ledger (
    id              BIGSERIAL PRIMARY KEY,
    customer_id     TEXT NOT NULL REFERENCES customers(id),
    delta           BIGINT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('reserve', 'release', 'purchase', 'adjustment')),
    reservation_id  UUID REFERENCES credit_reservations(id),
    purchase_id     UUID REFERENCES credit_purchases(id),
    note            TEXT,
    balance_after   BIGINT NOT NULL CHECK (balance_after >= 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX credit_ledger_customer_idx ON credit_ledger (customer_id, id DESC);
-- Hard guarantees: a purchase credits at most once; a reservation is released at most once.
CREATE UNIQUE INDEX credit_ledger_purchase_once ON credit_ledger (purchase_id) WHERE kind = 'purchase';
CREATE UNIQUE INDEX credit_ledger_release_once ON credit_ledger (reservation_id) WHERE kind = 'release';
CREATE UNIQUE INDEX credit_ledger_reserve_once ON credit_ledger (reservation_id) WHERE kind = 'reserve';

-- Stripe events already processed (deduplicates redeliveries).
CREATE TABLE stripe_events (
    id           TEXT PRIMARY KEY,
    type         TEXT NOT NULL,
    livemode     BOOLEAN NOT NULL,
    result       TEXT NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE usage_requests ADD COLUMN credits_charged INTEGER NOT NULL DEFAULT 0;
"""

V3_GRANTS_REPLACE_STRIPE = """
-- Payments now happen on the website; Railway only receives server-to-server credit grants.
DROP TABLE IF EXISTS stripe_events;
DROP INDEX IF EXISTS credit_ledger_purchase_once;
ALTER TABLE credit_ledger DROP COLUMN IF EXISTS purchase_id;
DROP TABLE IF EXISTS credit_purchases;

-- One row per payment the website reports. payment_id is the website's unique ID
-- (e.g. a Stripe Checkout session or PaymentIntent ID); a payment can be granted only once.
CREATE TABLE credit_grants (
    payment_id   TEXT PRIMARY KEY,
    customer_id  TEXT NOT NULL REFERENCES customers(id),
    credits      BIGINT NOT NULL CHECK (credits > 0),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX credit_grants_customer_idx ON credit_grants (customer_id, created_at DESC);

ALTER TABLE credit_ledger ADD COLUMN payment_id TEXT REFERENCES credit_grants(payment_id);
ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_kind_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_kind_check
    CHECK (kind IN ('reserve', 'release', 'grant', 'adjustment'));
CREATE UNIQUE INDEX credit_ledger_grant_once ON credit_ledger (payment_id) WHERE kind = 'grant';
"""

V4_CREDIT_LOTS_AND_EXPIRATION = """
-- Grants now say what they are and when they were bought. Existing grants keep their terms:
-- no purchase timestamp and no expiry (see GET /v1/admin/credits/expiry-report).
ALTER TABLE credit_grants ADD COLUMN grant_type TEXT NOT NULL DEFAULT 'paid'
    CHECK (grant_type IN ('paid', 'welcome'));
ALTER TABLE credit_grants ADD COLUMN purchased_at TIMESTAMPTZ;
ALTER TABLE credit_grants ADD COLUMN expires_at TIMESTAMPTZ;

-- A lot is one batch of credits with its own expiry. The balance is the sum of lot remainders.
--   welcome / adjustment: free credits, spent first, no expiry
--   paid: purchased credits, spent earliest-expiring first, expire 1 calendar year after purchase
--   legacy: balances that existed before lots; paid tier, no expiry (their terms are unchanged)
CREATE TABLE credit_lots (
    id           BIGSERIAL PRIMARY KEY,
    customer_id  TEXT NOT NULL REFERENCES customers(id),
    source       TEXT NOT NULL CHECK (source IN ('paid', 'welcome', 'adjustment', 'legacy')),
    payment_id   TEXT UNIQUE REFERENCES credit_grants(payment_id),
    granted_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ,                   -- NULL: never expires
    original     BIGINT NOT NULL CHECK (original > 0),
    remaining    BIGINT NOT NULL CHECK (remaining >= 0 AND remaining <= original),
    expired_at   TIMESTAMPTZ                    -- when its unspent credits were written off
);
CREATE INDEX credit_lots_customer_idx ON credit_lots (customer_id) WHERE remaining > 0;
CREATE INDEX credit_lots_expiry_idx ON credit_lots (expires_at) WHERE remaining > 0 AND expires_at IS NOT NULL;

-- Preserve every existing balance exactly, as one non-expiring legacy lot per customer.
INSERT INTO credit_lots (customer_id, source, original, remaining)
SELECT customer_id, 'legacy', balance, balance FROM credit_accounts WHERE balance > 0;

-- Which lots each reservation drew from, in spend order (refunds go back to the same lots).
CREATE TABLE credit_reservation_lots (
    reservation_id  UUID NOT NULL REFERENCES credit_reservations(id),
    seq             INTEGER NOT NULL,
    lot_id          BIGINT NOT NULL REFERENCES credit_lots(id),
    amount          BIGINT NOT NULL CHECK (amount > 0),
    PRIMARY KEY (reservation_id, seq)
);

-- Credits a refund could not return because their lot had expired by settlement time.
ALTER TABLE credit_reservations ADD COLUMN forfeited INTEGER NOT NULL DEFAULT 0 CHECK (forfeited >= 0);

ALTER TABLE credit_ledger ADD COLUMN lot_id BIGINT REFERENCES credit_lots(id);
ALTER TABLE credit_ledger DROP CONSTRAINT credit_ledger_kind_check;
ALTER TABLE credit_ledger ADD CONSTRAINT credit_ledger_kind_check
    CHECK (kind IN ('reserve', 'release', 'grant', 'adjustment', 'expire'));
-- A refund can now touch several lots: once per (reservation, lot).
DROP INDEX credit_ledger_release_once;
CREATE UNIQUE INDEX credit_ledger_release_once ON credit_ledger (reservation_id, lot_id) WHERE kind = 'release';
-- A lot expires once.
CREATE UNIQUE INDEX credit_ledger_expire_once ON credit_ledger (lot_id) WHERE kind = 'expire';
"""

V5_GRANT_PURCHASE_TIME_SOURCE = """
-- Where a paid grant's purchase time came from: 'verified' (sent by the website) or 'received'
-- (not sent; Railway's receive time was used). NULL for grants from before expiration existed.
ALTER TABLE credit_grants ADD COLUMN purchased_at_source TEXT
    CHECK (purchased_at_source IN ('verified', 'received'));
"""

V6_USAGE_CLARIFICATIONS = """
-- Plain-English requests can be answered with a clarifying question (never charged).
ALTER TABLE usage_operations DROP CONSTRAINT IF EXISTS usage_operations_status_check;
ALTER TABLE usage_operations ADD CONSTRAINT usage_operations_status_check
    CHECK (status IN ('ok', 'error', 'needs_clarification'));
"""

V7_GITHUB_IMPORTS = """
-- Customer self-service imports of public GitHub repos. Private to the customer that submitted
-- them; one import per (customer, repo, commit).
CREATE TABLE github_imports (
    id              UUID PRIMARY KEY,
    customer_id     TEXT NOT NULL REFERENCES customers(id),
    repo_url        TEXT NOT NULL,
    repo_full_name  TEXT NOT NULL,
    commit_sha      TEXT NOT NULL CHECK (commit_sha ~ '^[0-9a-f]{40}$'),
    entry_point     TEXT,
    status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'ready', 'failed')),
    stage           TEXT NOT NULL DEFAULT 'queued',
    failure_code    TEXT,
    failure_reason  TEXT,
    failure_details JSONB,
    operation       TEXT,
    manifest        JSONB,
    spec            JSONB,
    pins            JSONB,
    license_spdx    TEXT,
    license_text    TEXT,
    example_response JSONB,
    attempts        INTEGER NOT NULL DEFAULT 0,
    claimed_by      UUID,
    claimed_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    ready_at        TIMESTAMPTZ
);
CREATE UNIQUE INDEX github_imports_once ON github_imports (customer_id, lower(repo_full_name), commit_sha);
CREATE UNIQUE INDEX github_imports_operation ON github_imports (customer_id, operation)
    WHERE operation IS NOT NULL AND status IN ('running', 'ready');
CREATE INDEX github_imports_queue ON github_imports (status, created_at);
CREATE INDEX github_imports_customer ON github_imports (customer_id, created_at DESC);

-- Short-lived keys Cognex mints to verify an import through /v1/execute (never billed, never listed).
ALTER TABLE api_keys ADD COLUMN kind TEXT NOT NULL DEFAULT 'customer' CHECK (kind IN ('customer', 'import_check'));
ALTER TABLE api_keys ADD COLUMN scope TEXT;
"""

V8_PUBLISHED_IMPORTS = """
-- Imports added by the Cognex operator can be published under a Cognex name: callable by every
-- customer through POST /v1/execute. published_name reserves the name (also while the import is
-- still running); the operation is live only when published_at is set and the import is ready.
ALTER TABLE github_imports ADD COLUMN published_name TEXT;
ALTER TABLE github_imports ADD COLUMN published_summary TEXT;
ALTER TABLE github_imports ADD COLUMN published_at TIMESTAMPTZ;
CREATE UNIQUE INDEX github_imports_published_name ON github_imports (lower(published_name))
    WHERE published_name IS NOT NULL;
"""

V9_PUBLISHED_WHEN_TO_USE = """
-- Discovery: when an app or AI builder should pick a published operation (GET /v1/operations).
ALTER TABLE github_imports ADD COLUMN published_when_to_use TEXT;
"""

V10_GENERAL_IMPORTER = """
-- Saved repo configurations (operator): fill in what detection can't settle; reused by every
-- later import of the repo, by any customer.
CREATE TABLE repo_configs (
    repo        TEXT PRIMARY KEY,                -- lower-case OWNER/REPO
    config      JSONB NOT NULL,
    config_hash TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE github_imports ADD COLUMN runtime TEXT;
ALTER TABLE github_imports ADD COLUMN plan JSONB;
ALTER TABLE github_imports ADD COLUMN build_key TEXT;
ALTER TABLE github_imports ADD COLUMN config_hash TEXT;

-- Long-running operations: POST /v1/execute answers with a job id; GET /v1/jobs/{id} has the result.
-- Inputs are never stored; results are kept for a day.
CREATE TABLE execution_jobs (
    id              UUID PRIMARY KEY,
    customer_id     TEXT,                        -- NULL for the operator key
    key_id          UUID,
    operation       TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'ok', 'error')),
    output          JSONB,
    error_type      TEXT,
    error           TEXT,
    credits_charged INTEGER NOT NULL DEFAULT 0,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at      TIMESTAMPTZ,
    finished_at     TIMESTAMPTZ,
    expires_at      TIMESTAMPTZ NOT NULL DEFAULT now() + interval '1 day'
);
CREATE INDEX execution_jobs_customer ON execution_jobs (customer_id, created_at DESC);
"""

V11_IMPORT_GOAL = """
-- An optional plain-English goal ("PageRank on an edge list") that steers which operation an import exposes.
ALTER TABLE github_imports ADD COLUMN goal TEXT;
"""

V12_CATALOG_COLLECTIONS = """
-- Catalog collections: a named subset of the catalog for one product (GET /v1/operations?collection=NAME).
-- items: [{"operation": NAME} | {"repo": "owner/repo"} | both], listed in this order.
CREATE TABLE catalog_collections (
    name       TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    items      JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

V13_ENDUSER_ACCOUNTS = """
-- The end-user scheduling app (APP_PLAN.md): users sign in with Google only; one business per user for now.
CREATE TABLE app_users (
    id            UUID PRIMARY KEY,
    google_sub    TEXT NOT NULL UNIQUE,
    email         TEXT NOT NULL,
    name          TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE app_businesses (
    id          UUID PRIMARY KEY,
    owner_id    UUID NOT NULL UNIQUE REFERENCES app_users (id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    time_zone   TEXT NOT NULL DEFAULT 'UTC',
    country     TEXT,
    group_label TEXT NOT NULL DEFAULT '',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- Session tokens are opaque; only their SHA-256 is stored.
CREATE TABLE app_sessions (
    token_hash   TEXT PRIMARY KEY,
    user_id      UUID NOT NULL REFERENCES app_users (id) ON DELETE CASCADE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    revoked_at   TIMESTAMPTZ
);
CREATE INDEX app_sessions_user ON app_sessions (user_id);
CREATE TABLE app_login_codes (
    code_hash  TEXT PRIMARY KEY,
    user_id    UUID NOT NULL REFERENCES app_users (id) ON DELETE CASCADE,
    expires_at TIMESTAMPTZ NOT NULL,
    used_at    TIMESTAMPTZ
);
CREATE TABLE app_oauth_states (
    state_hash    TEXT PRIMARY KEY,
    code_verifier TEXT NOT NULL,
    return_to     TEXT NOT NULL,
    time_zone     TEXT,
    force_consent BOOLEAN NOT NULL DEFAULT false,
    expires_at    TIMESTAMPTZ NOT NULL,
    used_at       TIMESTAMPTZ
);
-- The business's Google connection: the refresh token encrypted with APP_TOKEN_KEY (AES-GCM).
CREATE TABLE app_google_connections (
    business_id       UUID PRIMARY KEY REFERENCES app_businesses (id) ON DELETE CASCADE,
    google_email      TEXT NOT NULL,
    refresh_token_enc BYTEA,
    key_version       INTEGER NOT NULL DEFAULT 1,
    scopes            TEXT[] NOT NULL DEFAULT '{}',
    status            TEXT NOT NULL CHECK (status IN ('ok', 'not_granted', 'needs_reconnect', 'disconnected')),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE app_staff (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    email       TEXT,
    skills      TEXT[] NOT NULL DEFAULT '{}',
    active      BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_staff_business ON app_staff (business_id);
CREATE TABLE app_rooms (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    type        TEXT,
    location    TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_rooms_business ON app_rooms (business_id);
"""


V14_ENDUSER_SCHEDULES = """
-- End-user app milestone 2: readable ids, opening hours, rule versions, proposals, schedules, and the link
-- between our schedule and the Google calendars and events we write.
ALTER TABLE app_staff ADD COLUMN ref TEXT;
ALTER TABLE app_rooms ADD COLUMN ref TEXT;
UPDATE app_staff SET ref = 's-' || substr(id::text, 1, 8) WHERE ref IS NULL;
UPDATE app_rooms SET ref = 'r-' || substr(id::text, 1, 8) WHERE ref IS NULL;
ALTER TABLE app_staff ALTER COLUMN ref SET NOT NULL;
ALTER TABLE app_rooms ALTER COLUMN ref SET NOT NULL;
CREATE UNIQUE INDEX app_staff_ref ON app_staff (business_id, ref);
CREATE UNIQUE INDEX app_rooms_ref ON app_rooms (business_id, ref);
CREATE TABLE app_hours (
    business_id UUID PRIMARY KEY REFERENCES app_businesses (id) ON DELETE CASCADE,
    slots       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE app_rule_sets (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    version     INTEGER NOT NULL,
    rules       JSONB NOT NULL,
    text        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (business_id, version)
);
CREATE TABLE app_proposals (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,
    request     JSONB NOT NULL,
    result      JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL,
    used_at     TIMESTAMPTZ
);
CREATE TABLE app_schedules (
    id           UUID PRIMARY KEY,
    business_id  UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    from_date    DATE NOT NULL,
    to_date      DATE NOT NULL,
    rule_set_id  UUID,
    status       TEXT NOT NULL CHECK (status IN ('draft', 'conflict', 'published', 'superseded')),
    request      JSONB NOT NULL,
    result       JSONB NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    published_at TIMESTAMPTZ
);
CREATE INDEX app_schedules_business ON app_schedules (business_id, created_at DESC);
CREATE TABLE app_calendars (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    owner_kind  TEXT NOT NULL CHECK (owner_kind IN ('staff', 'room')),
    owner_id    UUID NOT NULL,
    calendar_id TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, owner_kind, owner_id)
);
CREATE TABLE app_event_links (
    business_id  UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    key          TEXT NOT NULL,
    day          DATE NOT NULL,
    calendar_id  TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    schedule_id  UUID,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, key)
);
CREATE INDEX app_event_links_day ON app_event_links (business_id, day);
CREATE TABLE app_publish_jobs (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    schedule_id UUID NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'error')),
    counts      JSONB NOT NULL DEFAULT '{}',
    error       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ
);
"""


V15_ENDUSER_APPOINTMENTS = """
-- End-user app, section 7 step 1: dated customer appointments, their own calendar ("Appointments · <business>",
-- owner_kind 'business'), publish modes (a repair notifies the people it affects) and a log of who was notified.
CREATE TABLE app_appointments (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    type        TEXT NOT NULL,
    start_at    TIMESTAMP NOT NULL,              -- the business's local wall-clock time
    end_at      TIMESTAMP NOT NULL,
    room_id     UUID,
    customers   JSONB NOT NULL DEFAULT '[]',     -- [{"email", "name"}]
    status      TEXT NOT NULL CHECK (status IN ('booked', 'cancelled')),
    source      TEXT NOT NULL DEFAULT 'manual',
    invited_at  TIMESTAMPTZ,                     -- when the customers were first invited (never again after)
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_appointments_day ON app_appointments (business_id, start_at);
ALTER TABLE app_calendars DROP CONSTRAINT app_calendars_owner_kind_check;
ALTER TABLE app_calendars ADD CONSTRAINT app_calendars_owner_kind_check
    CHECK (owner_kind IN ('staff', 'room', 'business'));
ALTER TABLE app_publish_jobs ADD COLUMN mode TEXT NOT NULL DEFAULT 'publish';
CREATE TABLE app_notifications (
    id          BIGSERIAL PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    job_id      UUID,
    event_key   TEXT NOT NULL,
    action      TEXT NOT NULL CHECK (action IN ('invite', 'update', 'cancel')),
    recipients  INTEGER NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_notifications_business ON app_notifications (business_id, created_at DESC);
"""


V17_ENDUSER_ABSENCES = """
-- End-user app: staff absences ("Hana is sick on Tuesday"). The record is the source of truth: every repair,
-- placing, confirm and rebuild of a schedule covering it keeps the person away, and the slots of the fixed hours
-- that were left open because of it (nobody else could take them) stay left out until it is removed, when they
-- come back. id is the internal rule id (absence-<person>-<start>); left_open holds those slots as JSON.
CREATE TABLE app_absences (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    id          TEXT NOT NULL,
    person      TEXT NOT NULL,
    from_at     TIMESTAMP NOT NULL,
    to_at       TIMESTAMP NOT NULL,
    left_open   JSONB NOT NULL DEFAULT '[]',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, id),
    CHECK (to_at > from_at)
);
CREATE INDEX app_absences_time ON app_absences (business_id, from_at);
"""


V18_ENDUSER_EVENT_GUESTS = """
-- End-user app: how many guests each event we wrote has, so a deletion is logged as a notice only when Google
-- actually tells someone (NULL: written before this; worked out from the owner then).
ALTER TABLE app_event_links ADD COLUMN guests INTEGER;
"""


V19_ENDUSER_HORIZON = """
-- End-user app: a rolling horizon. Each business is kept published horizon_weeks ahead (built and published
-- quietly by a background job); app_week_status says what happened to each week the job (or "apply to future
-- weeks") tried: built, or not, with the reasons, for the owner's "needs you" list.
ALTER TABLE app_businesses ADD COLUMN horizon_weeks INTEGER NOT NULL DEFAULT 8 CHECK (horizon_weeks BETWEEN 0 AND 26);
CREATE TABLE app_week_status (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    first_day   DATE NOT NULL,
    last_day    DATE NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('built', 'conflict', 'error')),
    words       JSONB NOT NULL DEFAULT '[]',
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, first_day)
);
"""


V20_ENDUSER_AI_LIMIT = """
-- End-user app: plain-English requests (rules describe/answer, chat/answer) per business per day (the business's
-- own date), against a daily limit (ai_daily_limit, NULL = the default, APP_AI_DAILY_LIMIT or 100).
ALTER TABLE app_businesses ADD COLUMN ai_daily_limit INTEGER CHECK (ai_daily_limit >= 0);
CREATE TABLE app_ai_usage (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    day         DATE NOT NULL,
    calls       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (business_id, day)
);
"""


V21_ENDUSER_UNAVAILABLE = """
-- End-user app: "X is unavailable" for anything the business has, not only staff ("Room 2 is closed Thursday",
-- "Van 1 is in the shop"). The absence names one resource: kind 'staff' (a staff ref; kept away by an internal
-- unavailable rule) or kind 'resource' (a room/chair/car/machine ref; its slots in that time are taken out).
ALTER TABLE app_absences RENAME COLUMN person TO resource;
ALTER TABLE app_absences ADD COLUMN kind TEXT NOT NULL DEFAULT 'staff' CHECK (kind IN ('staff', 'resource'));
"""


V22_ENDUSER_WATCH = """
-- End-user app: watching our Google calendars for changes (customers declining, the owner editing by hand).
-- A channel is one Google push subscription on one calendar; Google POSTs to /app/v1/google/push with the
-- channel id and our token (only its hash is stored). Each calendar's sync token reads what changed since.
CREATE TABLE app_watch_channels (
    id           UUID PRIMARY KEY,
    business_id  UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    calendar_id  TEXT NOT NULL,
    resource_id  TEXT NOT NULL,
    token_hash   TEXT NOT NULL,
    expires_at   TIMESTAMPTZ,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    stopped_at   TIMESTAMPTZ,
    received     INTEGER NOT NULL DEFAULT 0,
    last_state   TEXT,
    last_message BIGINT,
    last_at      TIMESTAMPTZ
);
CREATE INDEX app_watch_channels_business ON app_watch_channels (business_id) WHERE stopped_at IS NULL;
CREATE TABLE app_calendar_sync (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    calendar_id TEXT NOT NULL,
    sync_token  TEXT NOT NULL,
    synced_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, calendar_id)
);
"""

V23_ENDUSER_AUTOMATIONS = """
-- End-user app: acting on what happens. A customer who declines their invite frees the slot ('declined': cancelled
-- without telling them, they know) and the slot is offered to the waiting list: an invite to the first N fitting
-- people, first "Yes" books it, the others are told it's gone; "No" or no reply by the limit goes to the next.
-- Each rule runs in a mode (off, ask first, automatic); every action is logged with what undoing it does.
ALTER TABLE app_appointments DROP CONSTRAINT app_appointments_status_check;
ALTER TABLE app_appointments ADD CONSTRAINT app_appointments_status_check
    CHECK (status IN ('booked', 'cancelled', 'declined'));
CREATE TABLE app_automations (
    business_id   UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    rule          TEXT NOT NULL CHECK (rule IN ('waitlist')),
    mode          TEXT NOT NULL DEFAULT 'off' CHECK (mode IN ('off', 'ask', 'auto')),
    batch         INTEGER NOT NULL DEFAULT 1 CHECK (batch BETWEEN 1 AND 3),
    reply_minutes INTEGER NOT NULL DEFAULT 120 CHECK (reply_minutes BETWEEN 15 AND 1440),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, rule)
);
CREATE TABLE app_waitlist (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    email       TEXT NOT NULL,
    name        TEXT,
    type        TEXT NOT NULL,
    days        TEXT[],                        -- weekday codes (MO..SU); NULL: any day
    from_time   TIME,                          -- NULL: any time
    to_time     TIME,
    first_day   DATE,                          -- NULL: from today
    last_day    DATE,                          -- NULL: no end
    move_from   UUID,                          -- their booking they'd give up for an earlier one
    status      TEXT NOT NULL DEFAULT 'waiting' CHECK (status IN ('waiting', 'offered', 'booked', 'removed')),
    booked      UUID,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_waitlist_business ON app_waitlist (business_id, created_at) WHERE status IN ('waiting', 'offered');
CREATE TABLE app_actions (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    rule        TEXT NOT NULL,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('proposed', 'done', 'failed', 'undone', 'dismissed', 'stale')),
    words       TEXT NOT NULL,
    emails      JSONB NOT NULL DEFAULT '[]',
    data        JSONB NOT NULL DEFAULT '{}',
    parent_id   UUID,
    undo_of     UUID,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_actions_business ON app_actions (business_id, created_at DESC);
CREATE TABLE app_offers (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    action_id   UUID NOT NULL,
    type        TEXT NOT NULL,
    start_at    TIMESTAMP NOT NULL,            -- the business's local wall-clock time
    end_at      TIMESTAMP NOT NULL,
    room_id     UUID,
    depth       INTEGER NOT NULL DEFAULT 1,    -- 1: freed by a decline or cancel; 2-3: freed by someone moving up
    skip_email  TEXT,                          -- who freed it (never offered it back)
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'taken', 'nobody', 'withdrawn')),
    expires_at  TIMESTAMP,                     -- the current invites' reply limit (local time)
    taken_by    UUID,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_offers_open ON app_offers (business_id) WHERE status = 'open';
CREATE TABLE app_offer_people (
    offer_id    UUID NOT NULL REFERENCES app_offers (id) ON DELETE CASCADE,
    waitlist_id UUID NOT NULL,
    email       TEXT NOT NULL,
    calendar_id TEXT,
    event_id    TEXT,
    status      TEXT NOT NULL DEFAULT 'invited'
                CHECK (status IN ('invited', 'accepted', 'declined', 'expired', 'lost', 'withdrawn', 'failed')),
    invited_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (offer_id, waitlist_id)
);
CREATE INDEX app_offer_people_event ON app_offer_people (event_id);
CREATE TABLE app_guest_answers (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    event_id    TEXT NOT NULL,
    email       TEXT NOT NULL,
    response    TEXT NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (business_id, event_id, email)
);
"""

V24_ENDUSER_STAFF_REWORK = """
-- End-user app: a staff member who declines a shift in their calendar is out for it (the same absence as "Jon is
-- sick" in chat): rule 'rework', off / ask first / automatic. Automatic changes only staff unless move_customers.
ALTER TABLE app_automations DROP CONSTRAINT app_automations_rule_check;
ALTER TABLE app_automations ADD CONSTRAINT app_automations_rule_check CHECK (rule IN ('waitlist', 'rework'));
ALTER TABLE app_automations ADD COLUMN move_customers BOOLEAN NOT NULL DEFAULT false;
"""

V25_ENDUSER_HAND_EDITS = """
-- End-user app: the owner's own edits in Google Calendar. A customer's event the owner deletes cancels the
-- booking without another email ('removed'); a move that breaks a rule and that the owner keeps leaves the
-- booking where they put it, staffed only if it can be (optional: an optional slot, listed in needs-you).
ALTER TABLE app_appointments DROP CONSTRAINT app_appointments_status_check;
ALTER TABLE app_appointments ADD CONSTRAINT app_appointments_status_check
    CHECK (status IN ('booked', 'cancelled', 'declined', 'removed'));
ALTER TABLE app_appointments ADD COLUMN optional BOOLEAN NOT NULL DEFAULT false;
"""


V26_ENDUSER_THREAD = """
-- End-user app: the owner's conversation with Cognex as one thread (a text thread; SMS later). Each message is the
-- owner's or Cognex's; Cognex's carry the buttons offered (each a reply: "1", "YES"...), the request they belong to,
-- and what they were about (customers by email, appointments, staff and resources by ref) so a later "move her to
-- Thursday" can be read. open: the latest Cognex message still waiting for a reply. item_key: a needs-you item
-- posted once.
CREATE TABLE app_thread (
    id          UUID PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    seq         BIGSERIAL,
    role        TEXT NOT NULL CHECK (role IN ('owner', 'cognex')),
    text        TEXT NOT NULL,
    buttons     JSONB NOT NULL DEFAULT '[]',
    proposal_id UUID REFERENCES app_proposals (id) ON DELETE SET NULL,
    about       JSONB NOT NULL DEFAULT '{}',
    state       TEXT NOT NULL DEFAULT 'done' CHECK (state IN ('open', 'done')),
    item_key    TEXT,
    data        JSONB NOT NULL DEFAULT '{}',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_thread_business_seq ON app_thread (business_id, seq DESC);
CREATE UNIQUE INDEX app_thread_item ON app_thread (business_id, item_key) WHERE item_key IS NOT NULL;
"""


V27_ENDUSER_WEEK_FIXES = """
-- End-user app: the fixes the solver tested for a week the horizon couldn't schedule ("add a hygienist", a milder
-- rule), offered as buttons in the thread; open messages may be several now (needs-you items wait side by side).
ALTER TABLE app_week_status ADD COLUMN fixes JSONB NOT NULL DEFAULT '[]';
"""


V28_ENDUSER_SMS = """
-- End-user app: texting Breachs. The owner links one mobile (E.164) with a 6-digit code we text (only its hash is
-- kept, with its expiry and tries); only a verified phone can text, and a phone is linked to one business at most.
-- opted_out: the phone said STOP (nothing is texted until START). texted_seq: the last thread message handled for
-- texting (replies to texts and needs-you items are texted, messages before the link never). Texts sent per
-- business per day against a limit (sms_daily_limit, NULL = APP_SMS_DAILY_LIMIT or 50). Inbound texts are kept by
-- Twilio's message id (a repeat is ignored) until read; strangers: numbers told once that they aren't linked
-- (only a hash of the number).
ALTER TABLE app_businesses ADD COLUMN sms_daily_limit INTEGER CHECK (sms_daily_limit >= 0);
CREATE TABLE app_phones (
    business_id  UUID PRIMARY KEY REFERENCES app_businesses (id) ON DELETE CASCADE,
    phone        TEXT NOT NULL,
    verified_at  TIMESTAMPTZ,
    code_hash    TEXT,
    code_expires TIMESTAMPTZ,
    code_tries   INTEGER NOT NULL DEFAULT 0,
    codes_day    DATE,
    codes_sent   INTEGER NOT NULL DEFAULT 0,
    code_sent_at TIMESTAMPTZ,
    opted_out    BOOLEAN NOT NULL DEFAULT false,
    texted_seq   BIGINT NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX app_phones_linked ON app_phones (phone) WHERE verified_at IS NOT NULL;
CREATE TABLE app_sms_usage (
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    day         DATE NOT NULL,
    sent        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (business_id, day)
);
CREATE TABLE app_sms_inbound (
    sid         TEXT PRIMARY KEY,
    business_id UUID NOT NULL REFERENCES app_businesses (id) ON DELETE CASCADE,
    body        TEXT,
    state       TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'working', 'done')),
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX app_sms_inbound_pending ON app_sms_inbound (business_id, created_at) WHERE state <> 'done';
CREATE TABLE app_sms_strangers (
    phone_hash TEXT PRIMARY KEY,
    told_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


V16_ENDUSER_BUSINESS_NAME = """
-- End-user app: the business name the owner sets (at sign-up or later; until then "<name>'s business",
-- name_set false), the calendar names we last wrote (renamed in Google when the business is renamed), and a
-- hash of each event's guest-visible content (a change only there notifies its guests; a rename never does).
ALTER TABLE app_businesses ADD COLUMN name_set BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE app_oauth_states ADD COLUMN business_name TEXT;
ALTER TABLE app_calendars ADD COLUMN summary TEXT;
ALTER TABLE app_event_links ADD COLUMN guest_hash TEXT;
"""


MIGRATIONS: List[Tuple[int, str, str]] = [
    (1, "accounts_keys_usage", V1_ACCOUNTS_KEYS_USAGE),
    (2, "prepaid_credits", V2_PREPAID_CREDITS),
    (3, "grants_replace_stripe", V3_GRANTS_REPLACE_STRIPE),
    (4, "credit_lots_and_expiration", V4_CREDIT_LOTS_AND_EXPIRATION),
    (5, "grant_purchase_time_source", V5_GRANT_PURCHASE_TIME_SOURCE),
    (6, "usage_clarifications", V6_USAGE_CLARIFICATIONS),
    (7, "github_imports", V7_GITHUB_IMPORTS),
    (8, "published_imports", V8_PUBLISHED_IMPORTS),
    (9, "published_when_to_use", V9_PUBLISHED_WHEN_TO_USE),
    (10, "general_importer", V10_GENERAL_IMPORTER),
    (11, "import_goal", V11_IMPORT_GOAL),
    (12, "catalog_collections", V12_CATALOG_COLLECTIONS),
    (13, "enduser_accounts", V13_ENDUSER_ACCOUNTS),
    (14, "enduser_schedules", V14_ENDUSER_SCHEDULES),
    (15, "enduser_appointments", V15_ENDUSER_APPOINTMENTS),
    (16, "enduser_business_name", V16_ENDUSER_BUSINESS_NAME),
    (17, "enduser_absences", V17_ENDUSER_ABSENCES),
    (18, "enduser_event_guests", V18_ENDUSER_EVENT_GUESTS),
    (19, "enduser_horizon", V19_ENDUSER_HORIZON),
    (20, "enduser_ai_limit", V20_ENDUSER_AI_LIMIT),
    (21, "enduser_unavailable", V21_ENDUSER_UNAVAILABLE),
    (22, "enduser_watch", V22_ENDUSER_WATCH),
    (23, "enduser_automations", V23_ENDUSER_AUTOMATIONS),
    (24, "enduser_staff_rework", V24_ENDUSER_STAFF_REWORK),
    (25, "enduser_hand_edits", V25_ENDUSER_HAND_EDITS),
    (26, "enduser_thread", V26_ENDUSER_THREAD),
    (27, "enduser_week_fixes", V27_ENDUSER_WEEK_FIXES),
    (28, "enduser_sms", V28_ENDUSER_SMS),
]


def migrate(conn) -> List[int]:
    """Apply pending migrations on `conn` (caller commits). Returns versions applied now."""
    conn.execute("SELECT pg_advisory_xact_lock(727274)")
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations ("
                 " version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
                 " applied_at TIMESTAMPTZ NOT NULL DEFAULT now())")
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    done = []
    for version, name, sql in MIGRATIONS:
        if version not in applied:
            conn.execute(sql)
            conn.execute("INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, name))
            done.append(version)
    return done
