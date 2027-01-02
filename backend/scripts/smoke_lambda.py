"""Execute from either extracted deployment package, without real credentials."""

import asyncio
import io
import json
import os
import sys
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd()))
import boto3

import lambda_config

kind = sys.argv[1]
os.environ.update(
    CONFIG_PARAMETER="/test",
    MCP_SERVER_URL="https://example.test/mcp/",
    MICROSOFT_REDIRECT_URI="https://example.test/auth/microsoft/callback",
    SYNC_ENABLED="false",
    SYNC_WORKER_IN_PROCESS="true",
)
config = {key: "test" for key in lambda_config.COMMON}
config.update(
    MICROSOFT_AUTHORITY="https://login.microsoftonline.com/common",
    POSTGRES_HOST="ep-test-pooler.us-east-2.aws.neon.tech",
    POSTGRES_PASSWORD=":/@%#",
    TOKEN_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
)


def request(path="/mcp/", data=None, token="alice", method="POST"):
    return lambda_api.handler(
        {
            "version": "2.0",
            "rawPath": path,
            "rawQueryString": "",
            "headers": {
                "authorization": "Bearer onmcp_" + token,
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "origin": "https://frontend.test",
                "host": "wrong.test",
                "x-forwarded-proto": "http",
            },
            "requestContext": {
                "domainName": "example.test",
                "http": {"path": path, "method": method, "sourceIp": "127.0.0.1"},
            },
            "body": json.dumps(data),
            "isBase64Encoded": False,
        },
        None,
    )


with patch.object(boto3, "client") as client:
    if kind == "api":
        config.update(APP_SESSION_SECRET="x" * 40, FRONTEND_ORIGIN="https://frontend.test")
        if "--workos" in sys.argv:
            config.update(
                WORKOS_AUTHKIT_DOMAIN="test.authkit.app", WORKOS_API_KEY="test", WORKOS_CLIENT_ID="test"
            )
    else:
        config["GOOGLE_CLOUD_VISION_API_KEY"] = "test"
    client.return_value.get_parameter.return_value = {
        "Parameter": {"Type": "SecureString", "Value": json.dumps(config)}
    }
    if kind == "api":
        import lambda_api
    else:
        import lambda_worker
    client.return_value.get_parameter.assert_called_once_with(Name="/test", WithDecryption=True)

from datetime import UTC

from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.database import engine

assert isinstance(engine.pool, NullPool) and settings.POSTGRES_TLS
assert settings.postgres_connect_args()["ssl"].check_hostname
assert settings.database_url.password == ":/@%#" and not settings.SYNC_WORKER_IN_PROCESS
if kind == "worker":
    import fitz

    from app.clients.graph_client import composite_page
    from app.utils.pdf_extract import extract_pdf_text, render_pdf_page

    assert composite_page([], {}, [[(0, 0), (100, 100)]])
    with fitz.open() as doc:
        doc.new_page().insert_text((50, 50), "Checkpoint")
        binary = doc.tobytes()
    assert "Checkpoint" in extract_pdf_text(binary, text_threshold=5).page_texts[0]
    assert render_pdf_page(binary, 0, render_dpi=72).startswith(b"\x89PNG")
    for _ in range(2):
        assert lambda_worker.handler({"action": "drain"}, None) == {"status": "paused"}
    with patch.object(boto3, "client") as scheduler:
        from datetime import datetime

        from sync.drain import schedule

        os.environ.update(
            WORKER_ALIAS="alias", SCHEDULE_GROUP="group", SCHEDULER_ROLE="role", FAILURE_QUEUE="queue"
        )
        schedule(datetime.now(UTC))
        spec = scheduler.return_value.create_schedule.call_args.kwargs
        assert spec["ActionAfterCompletion"] == "DELETE"
        assert json.loads(spec["Target"]["Input"]) == {"action": "drain"}
        assert spec["Target"]["Arn"] == "alias"
    assert "fastmcp" not in sys.modules
elif "--workos" in sys.argv:
    meta = request("/.well-known/oauth-protected-resource", method="GET")
    assert meta["statusCode"] == 200 and "example.test/mcp" in meta["body"], meta
else:
    from datetime import datetime, timedelta

    from app.core.auth import get_current_user_id
    from app.core.exceptions import GraphDeferred
    from app.routers.deps import get_sync_service
    from app.schemas import ResolvedMCPConnection, SearchSnippet
    from app.services.mcp_connection_service import MCPConnectionService
    from app.services.search_service import SearchService

    async def throttled():
        raise GraphDeferred(datetime.now(UTC) + timedelta(minutes=5))

    with patch.dict(
        lambda_api.app.dependency_overrides,
        {get_current_user_id: lambda: 1, get_sync_service: throttled},
    ):
        limited = request("/api/notebooks/refresh")
        assert limited["statusCode"] == 429 and 295 <= int(limited["headers"]["retry-after"]) <= 300

    async def resolve(token):
        if token in ("onmcp_alice", "onmcp_bob"):
            uid = 1 if token.endswith("alice") else 2
            return ResolvedMCPConnection(
                mcp_connection_id=uid + 100,
                user_id=uid,
                allowed_notebook_ids=[uid],
                walkthrough_completed=True,
            )

    with (
        patch.object(MCPConnectionService, "resolve_token", side_effect=resolve),
        patch.object(
            SearchService,
            "search",
            return_value=[SearchSnippet(snippet_id="1", page="test", text="PRIVATE_RESULT")],
        ) as search,
    ):
        init = request(
            data={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "local", "version": "1"},
                },
            }
        )
        assert init["statusCode"] == 200 and "mcp-session-id" not in init["headers"], init
        assert init["headers"]["access-control-allow-origin"] == "https://frontend.test"
        assert "onenote_search" in request(data={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["body"]
        call = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "onenote_search", "arguments": {"query": "PRIVATE_QUERY"}},
        }
        logs = io.StringIO()
        with redirect_stdout(logs):
            for token, scope in (("alice", [1]), ("bob", [2])):
                reply = request(data=call, token=token)
                assert "PRIVATE_RESULT" in reply["body"], reply
                assert search.await_args.kwargs["notebook_ids"] == scope
        assert "response_bytes" in logs.getvalue() and "PRIVATE_" not in logs.getvalue()
        with patch.object(SearchService, "expand_snippets", return_value=[]) as expand:
            request(
                data={
                    **call,
                    "params": {"name": "onenote_expand_snippets", "arguments": {"snippet_ids": ["1"]}},
                },
                token="bob",
            )
            assert expand.await_args.kwargs["allowed_notebook_ids"] == [2]
        assert request(data=call, token="invalid")["statusCode"] == 401
        assert request("/mcp", data=call)["headers"]["location"] == "https://example.test/mcp/"
        assert request("/auth/microsoft/callback", method="GET")["statusCode"] == 400
        assert request("/api/notebooks", method="GET")["statusCode"] == 401
        assert not asyncio.all_tasks(asyncio.get_event_loop())
        assert not any(name in sys.modules for name in ("fitz", "PIL.Image", "sync.worker"))
print(f"{kind} Lambda smoke passed")
