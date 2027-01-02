"""Load one function-specific SecureString at cold start, before importing app."""

import json
import logging
import os

COMMON = {
    "POSTGRES_HOST",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "TOKEN_ENCRYPTION_KEY",
    "MICROSOFT_CLIENT_ID",
    "MICROSOFT_CLIENT_SECRET",
    "MICROSOFT_AUTHORITY",
    "MICROSOFT_SCOPES",
}
API = {"APP_SESSION_SECRET", "FRONTEND_ORIGIN"}
WORKOS = {"WORKOS_AUTHKIT_DOMAIN", "WORKOS_API_KEY", "WORKOS_CLIENT_ID"}


def validate(kind: str, values: dict) -> None:
    required = COMMON | (API if kind == "api" else {"GOOGLE_CLOUD_VISION_API_KEY"})
    if kind == "api" and WORKOS.intersection(values):
        required |= WORKOS
    if set(values) != required or not all(isinstance(v, str) and v for v in values.values()):
        raise ValueError
    if not values["POSTGRES_HOST"].endswith(".neon.tech") or "-pooler." not in values["POSTGRES_HOST"]:
        raise ValueError
    if kind == "api" and not values["FRONTEND_ORIGIN"].startswith("https://"):
        raise ValueError
    if not values["MICROSOFT_AUTHORITY"].startswith("https://login.microsoftonline.com/"):
        raise ValueError
    if len(json.dumps(values).encode()) > 4096:
        raise ValueError


def configure(kind: str) -> None:
    # Existing library logs can include callback query strings, note text, Graph
    # URLs, exception details or OCR keys. Emit only explicit JSON metrics here.
    logging.disable(logging.CRITICAL)
    os.environ.update(
        SYNC_WORKER_IN_PROCESS="false",
        POSTGRES_TLS="true",
        POSTGRES_POOLED="true",
        LAMBDA_COMPONENT=kind,
        FASTMCP_HOME="/tmp/fastmcp",
        FASTMCP_ENABLE_RICH_LOGGING="false",
    )
    try:
        import boto3
        from botocore.config import Config

        ssm = boto3.client(
            "ssm", config=Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 2})
        )
        param = ssm.get_parameter(Name=os.environ["CONFIG_PARAMETER"], WithDecryption=True)["Parameter"]
        if param["Type"] != "SecureString":
            raise ValueError
        values = json.loads(param["Value"])
        validate(kind, values)
        if kind == "worker":
            # The sync process never authenticates browser sessions or serves HTTP.
            os.environ.update(
                APP_SESSION_SECRET="",
                FRONTEND_ORIGIN="",
                MCP_SERVER_URL="",
                MICROSOFT_REDIRECT_URI="",
                SYNC_PAGE_WORKER_CONCURRENCY="1",
            )
        os.environ.update(values)
    except Exception:
        raise RuntimeError("Lambda configuration unavailable or invalid") from None
