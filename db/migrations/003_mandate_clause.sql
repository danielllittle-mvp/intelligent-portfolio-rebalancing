-- Mandate clauses for citations (requires the pgvector extension).
CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE mandate_clause (
    clause_id    text PRIMARY KEY,
    portfolio_id text REFERENCES portfolio,
    clause_ref   text NOT NULL,
    body         text NOT NULL,
    embedding    vector(1024)               -- Amazon Titan Text Embeddings V2, 1024 dimensions
);
CREATE INDEX ON mandate_clause USING hnsw (embedding vector_cosine_ops);
CREATE INDEX ON mandate_clause USING gin (to_tsvector('english', body));   -- keyword half of hybrid search

ALTER TABLE mandate_clause ENABLE ROW LEVEL SECURITY;
CREATE POLICY clause_entitled ON mandate_clause USING (
    portfolio_id IN (SELECT portfolio_id FROM entitlement WHERE user_id = current_setting('app.user_id', true))
);
GRANT SELECT ON mandate_clause TO copilot_app;
