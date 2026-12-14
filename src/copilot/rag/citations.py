"""Mandate clause retrieval for citations.

Rules are loaded as structured data by portfolio ID; this module never decides which rules apply.
It supplies the policy language behind each rule (looked up by clause reference) and hybrid search
over clauses for the citation evaluation and for drafting rules when a mandate is onboarded.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import Protocol

import numpy as np

DIMENSIONS = 1024


class Embedder(Protocol):
    model_id: str
    def embed(self, text: str) -> np.ndarray: ...


class TitanEmbedder:
    """Amazon Titan Text Embeddings V2 through Bedrock (1,024 dimensions, normalized)."""
    model_id = "amazon.titan-embed-text-v2:0"

    def __init__(self, region: str) -> None:
        import boto3
        self.client = boto3.client("bedrock-runtime", region_name=region)

    def embed(self, text: str) -> np.ndarray:
        body = json.dumps({"inputText": text, "dimensions": DIMENSIONS, "normalize": True})
        resp = self.client.invoke_model(modelId=self.model_id, body=body)
        return np.array(json.loads(resp["body"].read())["embedding"])


class HashingEmbedder:
    """Deterministic offline embedder for tests: hashed bag of words, L2-normalized.  Not semantic."""
    model_id = "hashing-v1"

    def embed(self, text: str) -> np.ndarray:
        v = np.zeros(DIMENSIONS)
        for tok in _tokens(text):
            v[int(hashlib.md5(tok.encode()).hexdigest(), 16) % DIMENSIONS] += 1.0
        n = np.linalg.norm(v)
        return v / n if n else v


_STOP = {"the", "of", "a", "an", "in", "to", "and", "or", "by", "at", "be", "shall", "any", "as", "for", "on"}


def _tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9%]+", text.lower()) if t not in _STOP]


@dataclass(frozen=True)
class Clause:
    portfolio_id: str
    clause_ref: str
    body: str


@dataclass(frozen=True)
class Hit:
    clause: Clause
    score: float


class ClauseIndex:
    """In-memory hybrid index (keyword BM25-style plus vector cosine).  PgClauseIndex mirrors it in SQL."""

    def __init__(self, embedder: Embedder, keyword_weight: float = 0.5) -> None:
        self.embedder = embedder
        self.keyword_weight = keyword_weight
        self.clauses: list[Clause] = []
        self.vectors: list[np.ndarray] = []

    def add(self, clauses: list[Clause]) -> None:
        for c in clauses:
            self.clauses.append(c)
            self.vectors.append(self.embedder.embed(c.body))

    def by_ref(self, portfolio_id: str, clause_ref: str) -> Clause | None:
        return next((c for c in self.clauses if c.portfolio_id == portfolio_id and c.clause_ref == clause_ref), None)

    def clauses_for(self, portfolio_id: str) -> list[Clause]:
        return [c for c in self.clauses if c.portfolio_id == portfolio_id]

    def search(self, query: str, portfolio_id: str, k: int = 3) -> list[Hit]:
        idx = [i for i, c in enumerate(self.clauses) if c.portfolio_id == portfolio_id]   # tenant filter first
        if not idx:
            return []
        q_vec = self.embedder.embed(query)
        q_tok = set(_tokens(query))
        n_docs = len(idx)
        df = {t: sum(t in set(_tokens(self.clauses[i].body)) for i in idx) for t in q_tok}
        scored = []
        for i in idx:
            toks = _tokens(self.clauses[i].body)
            kw = sum(math.log(1 + n_docs / (1 + df[t])) for t in q_tok if t in toks)
            kw /= (1 + sum(math.log(1 + n_docs / (1 + df[t])) for t in q_tok)) or 1
            cos = float(q_vec @ self.vectors[i])
            scored.append(Hit(self.clauses[i], self.keyword_weight * kw + (1 - self.keyword_weight) * cos))
        return sorted(scored, key=lambda h: h.score, reverse=True)[:k]


class PgClauseIndex:
    """pgvector implementation: hybrid score = keyword rank + cosine similarity, with row-level security."""

    SQL = """
        SELECT clause_ref, body,
               0.5 * ts_rank(to_tsvector('english', body), plainto_tsquery('english', %(q)s))
             + 0.5 * (1 - (embedding <=> %(vec)s::vector)) AS score
        FROM mandate_clause WHERE portfolio_id = %(pid)s
        ORDER BY score DESC LIMIT %(k)s"""

    def __init__(self, conn, embedder: Embedder) -> None:
        self.conn, self.embedder = conn, embedder

    def by_ref(self, portfolio_id: str, clause_ref: str) -> Clause | None:
        with self.conn.cursor() as cur:
            cur.execute("SELECT body FROM mandate_clause WHERE portfolio_id = %s AND clause_ref = %s",
                        (portfolio_id, clause_ref))
            row = cur.fetchone()
        self.conn.commit()
        return Clause(portfolio_id, clause_ref, row[0]) if row else None

    def clauses_for(self, portfolio_id: str) -> list[Clause]:
        with self.conn.cursor() as cur:
            cur.execute("SELECT clause_ref, body FROM mandate_clause WHERE portfolio_id = %s ORDER BY clause_ref",
                        (portfolio_id,))
            rows = cur.fetchall()
        self.conn.commit()
        return [Clause(portfolio_id, ref, body) for ref, body in rows]

    def search(self, user_id: str, query: str, portfolio_id: str, k: int = 3) -> list[Hit]:
        vec = "[" + ",".join(f"{x:.6f}" for x in self.embedder.embed(query)) + "]"
        with self.conn.transaction():
            cur = self.conn.cursor()
            cur.execute("SET LOCAL ROLE copilot_app")
            cur.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))
            cur.execute(self.SQL, {"q": query, "vec": vec, "pid": portfolio_id, "k": k})
            return [Hit(Clause(portfolio_id, ref, body), float(score)) for ref, body, score in cur.fetchall()]


RULE_QUERIES = {
    "issuer_max": "maximum percentage of assets in any single issuer",
    "ig_min": "minimum percentage rated investment grade",
    "exclusion": "restricted list securities not purchase or hold",
    "sector_max": "maximum percentage in a sector",
    "duration_band": "effective duration within years of the benchmark",
}


def citation_recall(rule_set, index: ClauseIndex, k: int = 3) -> float:
    """Share of rules whose source clause appears in the top k results for a description of the rule."""
    hits = [any(h.clause.clause_ref == r.clause_ref for h in index.search(RULE_QUERIES[r.rule_type],
                                                                             rule_set.portfolio_id, k))
            for r in rule_set.rules]
    return sum(hits) / len(hits) if hits else 1.0


def write_clauses(conn, clauses: list[Clause], embedder: Embedder) -> None:
    """Embed and store mandate clauses (as the database owner, during onboarding or seeding)."""
    with conn.cursor() as cur:
        for c in clauses:
            vec = "[" + ",".join(f"{x:.6f}" for x in embedder.embed(c.body)) + "]"
            cur.execute("INSERT INTO mandate_clause VALUES (%s, %s, %s, %s, %s::vector) ON CONFLICT DO NOTHING",
                        (f"{c.portfolio_id}:{c.clause_ref}", c.portfolio_id, c.clause_ref, c.body, vec))
    conn.commit()
