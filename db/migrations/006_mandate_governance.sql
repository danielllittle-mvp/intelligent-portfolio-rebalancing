-- Mandate governance: drafted rule sets are completed and approved by a second person before they
-- can govern any proposal.  The service layer enforces the workflow; the database enforces the two
-- controls that must hold even if the service were bypassed:
--   1. Four-eyes approval: a rule set can move from draft to approved only when the approver is a
--      mandate reviewer for the portfolio, is the session's own user, and did not create the draft.
--   2. Immutability: rules can be added or changed only while their rule set is a draft.

-- Rule set lifecycle metadata ----------------------------------------------------------------------
ALTER TABLE rule_set DROP CONSTRAINT IF EXISTS rule_set_status_check;
ALTER TABLE rule_set ADD CONSTRAINT rule_set_status_check
    CHECK (status IN ('draft', 'approved', 'retired', 'rejected'));
ALTER TABLE rule_set ADD COLUMN IF NOT EXISTS created_by    text NOT NULL DEFAULT 'seed';
ALTER TABLE rule_set ADD COLUMN IF NOT EXISTS created_at    timestamptz NOT NULL DEFAULT now();
ALTER TABLE rule_set ADD COLUMN IF NOT EXISTS approved_at   timestamptz;
ALTER TABLE rule_set ADD COLUMN IF NOT EXISTS open_clauses  jsonb NOT NULL DEFAULT '[]';  -- clauses awaiting review
ALTER TABLE rule_set ADD COLUMN IF NOT EXISTS decision_note text;                          -- rejection reason, etc.

-- Mandate reviewers: a role separate from portfolio entitlement -------------------------------------
CREATE TABLE IF NOT EXISTS mandate_reviewer (
    user_id      text REFERENCES app_user,
    portfolio_id text REFERENCES portfolio,
    PRIMARY KEY (user_id, portfolio_id)
);
GRANT SELECT ON mandate_reviewer TO copilot_app;

-- Row-level security: entitled users and reviewers can see and draft a portfolio's rule sets ----
DROP POLICY IF EXISTS rule_set_entitled ON rule_set;
CREATE POLICY rule_set_access ON rule_set
    USING (
        portfolio_id IN (SELECT portfolio_id FROM entitlement WHERE user_id = current_setting('app.user_id', true))
        OR portfolio_id IN (SELECT portfolio_id FROM mandate_reviewer WHERE user_id = current_setting('app.user_id', true))
    )
    WITH CHECK (
        portfolio_id IN (SELECT portfolio_id FROM entitlement WHERE user_id = current_setting('app.user_id', true))
        OR portfolio_id IN (SELECT portfolio_id FROM mandate_reviewer WHERE user_id = current_setting('app.user_id', true))
    );
GRANT INSERT, UPDATE ON rule_set, rule TO copilot_app;

-- Control 1: four-eyes approval ---------------------------------------------------------------------
CREATE OR REPLACE FUNCTION enforce_rule_set_approval() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    session_user_id text := current_setting('app.user_id', true);
BEGIN
    IF NEW.status = 'approved' AND OLD.status <> 'approved' THEN
        IF OLD.status <> 'draft' THEN
            RAISE EXCEPTION 'Only a draft rule set can be approved (was %)', OLD.status;
        END IF;
        IF NEW.approved_by IS NULL OR NEW.approved_by = NEW.created_by THEN
            RAISE EXCEPTION 'Four-eyes rule: the creator of rule set % cannot approve it', NEW.rule_set_id;
        END IF;
        IF session_user_id IS NOT NULL AND session_user_id <> '' AND NEW.approved_by <> session_user_id THEN
            RAISE EXCEPTION 'Approver must be the session user';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM mandate_reviewer
                       WHERE user_id = NEW.approved_by AND portfolio_id = NEW.portfolio_id) THEN
            RAISE EXCEPTION '% is not a mandate reviewer for %', NEW.approved_by, NEW.portfolio_id;
        END IF;
    END IF;
    IF OLD.status IN ('rejected', 'retired') AND NEW.status <> OLD.status THEN
        RAISE EXCEPTION 'A % rule set cannot change status', OLD.status;
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS rule_set_approval ON rule_set;
CREATE TRIGGER rule_set_approval BEFORE UPDATE ON rule_set
    FOR EACH ROW EXECUTE FUNCTION enforce_rule_set_approval();

-- Control 2: rules are immutable once their rule set leaves draft ---------------------------------
CREATE OR REPLACE FUNCTION enforce_rule_immutability() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    parent_status text;
BEGIN
    SELECT status INTO parent_status FROM rule_set
        WHERE rule_set_id = COALESCE(NEW.rule_set_id, OLD.rule_set_id);
    -- The owner loads approved seed data directly; every application session is copilot_app.
    IF parent_status <> 'draft' AND current_user = 'copilot_app' THEN
        RAISE EXCEPTION 'Rules of a % rule set cannot be changed', parent_status;
    END IF;
    RETURN COALESCE(NEW, OLD);
END $$;
DROP TRIGGER IF EXISTS rule_immutable ON rule;
CREATE TRIGGER rule_immutable BEFORE INSERT OR UPDATE OR DELETE ON rule
    FOR EACH ROW EXECUTE FUNCTION enforce_rule_immutability();
