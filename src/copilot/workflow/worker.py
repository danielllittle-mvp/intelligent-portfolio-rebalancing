"""Workflow worker for ECS: resumes any proposal that is mid-flow, then polls."""
from __future__ import annotations

import time

import psycopg
import structlog

from copilot.config import AWS_REGION, db_dsn
from copilot.data.repository import PostgresRepository
from copilot.logging_setup import configure
from copilot.parsing.llm_parse import LiteLLMClient
from copilot.workflow.engine import Engine, EngineConfig
from copilot.workflow.store import AuditLog, PostgresProposalStore

POLL_SECONDS = 2


def main() -> None:
    configure()
    log = structlog.get_logger()
    conn = psycopg.connect(db_dsn())
    engine = Engine(PostgresRepository(conn), PostgresProposalStore(conn), LiteLLMClient(), AuditLog(conn),
                    EngineConfig(narrative_client=LiteLLMClient()))
    log.info("worker_started", region=AWS_REGION)
    while True:
        resumed = engine.resume_all()
        if resumed:
            log.info("resumed", proposals=resumed)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
