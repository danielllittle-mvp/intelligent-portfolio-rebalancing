-- Every mandate clause needs a recorded disposition before a rule set can be approved: implemented by
-- a cited rule, or dismissed by a named person with a reason.  Dismissals are stored with the rule set.
ALTER TABLE rule_set ADD COLUMN IF NOT EXISTS dismissed_clauses jsonb NOT NULL DEFAULT '[]';  -- [clause_ref, reason, user_id]
