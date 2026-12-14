-- Idempotency keys are scoped to the caller and bound to the request they first created.
--   * Uniqueness is per (requested_by, idempotency_key): one user's key can never return another
--     user's proposal.
--   * request_fingerprint is a hash of the portfolio, request text, and pinned dates.  Reusing a key
--     with different inputs is rejected rather than silently returning the earlier proposal.
ALTER TABLE proposal DROP CONSTRAINT IF EXISTS proposal_idempotency_key_key;
ALTER TABLE proposal ADD COLUMN IF NOT EXISTS request_fingerprint text NOT NULL DEFAULT '';
ALTER TABLE proposal ADD CONSTRAINT proposal_owner_idempotency_key UNIQUE (requested_by, idempotency_key);
