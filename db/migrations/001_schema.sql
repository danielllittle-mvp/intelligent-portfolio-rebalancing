-- Fixed income rebalancing copilot: core schema.
-- Point-in-time convention: valid_from/valid_to = when a fact was true in the world;
-- recorded_at = when the system learned it.  A read "as of D, known as of K" uses both.

-- Users and entitlements -------------------------------------------------------
CREATE TABLE app_user (
    user_id      text PRIMARY KEY,          -- Cognito subject
    display_name text NOT NULL
);

CREATE TABLE portfolio (
    portfolio_id text PRIMARY KEY,
    name         text NOT NULL,
    benchmark_id text NOT NULL
);

CREATE TABLE entitlement (
    user_id      text REFERENCES app_user,
    portfolio_id text REFERENCES portfolio,
    PRIMARY KEY (user_id, portfolio_id)
);

-- Security master (synthetic bonds) -------------------------------------------
CREATE TABLE bond (
    bond_id      text PRIMARY KEY,          -- synthetic CUSIP-like identifier
    issuer_id    text NOT NULL,
    sector       text NOT NULL,
    lot_size     numeric NOT NULL DEFAULT 1000,
    is_synthetic boolean NOT NULL DEFAULT true
);

-- Bond analytics, point in time (ratings and analytics can be corrected later)
CREATE TABLE bond_analytics (
    bond_id          text REFERENCES bond,
    valid_from       date NOT NULL,
    valid_to         date NOT NULL DEFAULT '9999-12-31',
    recorded_at      timestamptz NOT NULL DEFAULT now(),
    rating           text NOT NULL,         -- e.g. 'BBB-'
    is_ig            boolean NOT NULL,
    price            numeric NOT NULL,      -- per 100 par
    yield_pct        numeric NOT NULL,
    oas_bps          numeric NOT NULL,
    eff_duration     numeric NOT NULL,      -- years
    spread_duration  numeric NOT NULL,      -- years
    krd_2y numeric NOT NULL, krd_5y numeric NOT NULL, krd_10y numeric NOT NULL, krd_30y numeric NOT NULL,
    PRIMARY KEY (bond_id, valid_from, recorded_at)
);

-- Holdings, point in time ------------------------------------------------------
CREATE TABLE holding (
    portfolio_id text REFERENCES portfolio,
    bond_id      text REFERENCES bond,
    valid_from   date NOT NULL,
    valid_to     date NOT NULL DEFAULT '9999-12-31',
    recorded_at  timestamptz NOT NULL DEFAULT now(),
    par_amount   numeric NOT NULL,
    PRIMARY KEY (portfolio_id, bond_id, valid_from, recorded_at)
);

CREATE TABLE benchmark_weight (
    benchmark_id text NOT NULL,
    bond_id      text REFERENCES bond,
    as_of        date NOT NULL,
    weight       numeric NOT NULL,
    PRIMARY KEY (benchmark_id, bond_id, as_of)
);

-- Mandate rules: versioned, effective-dated, approved ---------------------------
CREATE TABLE rule_set (
    rule_set_id    text PRIMARY KEY,
    portfolio_id   text REFERENCES portfolio,
    version        int  NOT NULL,
    effective_from date NOT NULL,
    effective_to   date NOT NULL DEFAULT '9999-12-31',
    status         text NOT NULL CHECK (status IN ('draft', 'approved', 'retired')),
    approved_by    text,
    UNIQUE (portfolio_id, version)
);

CREATE TABLE rule (
    rule_id      text PRIMARY KEY,
    rule_set_id  text REFERENCES rule_set,
    rule_type    text NOT NULL CHECK (rule_type IN ('issuer_max', 'ig_min', 'exclusion', 'sector_max')),
    params       jsonb NOT NULL,            -- e.g. {"max_weight": 0.03}
    clause_ref   text NOT NULL              -- e.g. "IPS s.4.2"
);

-- Proposals and audit -----------------------------------------------------------
CREATE TABLE proposal (
    proposal_id      text PRIMARY KEY,
    idempotency_key  text NOT NULL UNIQUE,
    portfolio_id     text REFERENCES portfolio,
    requested_by     text REFERENCES app_user,
    request_text     text NOT NULL,
    state            text NOT NULL,
    intent           jsonb,
    pinned_inputs    jsonb,                 -- snapshot ids, recorded_at, rule_set_id, model/prompt versions
    result           jsonb,
    error            text,
    retry_from       text,                  -- state to resume from after a recoverable failure
    version          int NOT NULL DEFAULT 0, -- optimistic concurrency: a save must match the version read
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
    audit_id     bigserial PRIMARY KEY,
    proposal_id  text,
    user_id      text,
    event        text NOT NULL,
    detail       jsonb NOT NULL,
    at           timestamptz NOT NULL DEFAULT now()
);

-- Application role: the API connects as the owner, then SET ROLE copilot_app and
-- SET app.user_id = '<validated subject>' for every request, so row-level security applies.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'copilot_app') THEN
        CREATE ROLE copilot_app NOLOGIN;
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO copilot_app;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO copilot_app;
GRANT INSERT, UPDATE ON proposal, audit_log TO copilot_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO copilot_app;

-- Row-level security: a session sets app.user_id after token validation ---------
ALTER TABLE holding  ENABLE ROW LEVEL SECURITY;
ALTER TABLE proposal ENABLE ROW LEVEL SECURITY;
ALTER TABLE rule_set ENABLE ROW LEVEL SECURITY;

CREATE POLICY holding_entitled ON holding USING (
    portfolio_id IN (SELECT portfolio_id FROM entitlement WHERE user_id = current_setting('app.user_id', true))
);
CREATE POLICY rule_set_entitled ON rule_set USING (
    portfolio_id IN (SELECT portfolio_id FROM entitlement WHERE user_id = current_setting('app.user_id', true))
);
CREATE POLICY proposal_owner ON proposal USING (
    requested_by = current_setting('app.user_id', true)
);
