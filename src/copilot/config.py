"""Configuration from environment variables (set by ECS in AWS, or a local .env)."""
from __future__ import annotations

import json
import os


def db_dsn() -> str:
    """Build a PostgreSQL connection string.  In AWS, DB_CREDENTIALS is injected from Secrets Manager."""
    if dsn := os.environ.get("DATABASE_URL"):
        return dsn
    creds = json.loads(os.environ.get("DB_CREDENTIALS", '{"username": "copilot", "password": "copilot_dev_only"}'))
    host = os.environ.get("DB_HOST", "localhost")
    name = os.environ.get("DB_NAME", "copilot")
    port = os.environ.get("DB_PORT", "5432")
    return f"postgresql://{creds['username']}:{creds['password']}@{host}:{port}/{name}"


COGNITO_USER_POOL_ID = os.environ.get("COGNITO_USER_POOL_ID", "")
COGNITO_CLIENT_ID = os.environ.get("COGNITO_CLIENT_ID", "")
AWS_REGION = os.environ.get("AWS_REGION", "us-west-2")
LOCAL_MODEL_URL = os.environ.get("LOCAL_MODEL_URL", "http://localhost:11434")
LOCAL_MODEL = os.environ.get("LOCAL_MODEL", "ollama/qwen2.5:7b-instruct")
# Set to the Bedrock model or inference profile enabled in your account, prefixed "bedrock/".
EXTERNAL_MODEL = os.environ.get("EXTERNAL_MODEL", "")
SNAPSHOT_MAX_AGE_DAYS = int(os.environ.get("SNAPSHOT_MAX_AGE_DAYS", "3"))
