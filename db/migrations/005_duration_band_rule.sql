-- IPS 3.1 duration band becomes an enforceable mandate rule type:
-- portfolio effective duration within +/- max_active_years of the benchmark's.
ALTER TABLE rule DROP CONSTRAINT IF EXISTS rule_rule_type_check;
ALTER TABLE rule ADD CONSTRAINT rule_rule_type_check
    CHECK (rule_type IN ('issuer_max', 'ig_min', 'exclusion', 'sector_max', 'duration_band'));
