"""From backend: uv run python -m scripts.smoke_mcp_transport

Exercise the mounted MCP endpoint without Postgres, WorkOS or Microsoft Graph.
Each TestClient lifespan builds a new FastMCP HTTP session manager, simulating
requests routed to different Lambda environments.
"""

import json
from pathlib import Path
from unittest.mock import patch

from dotenv import load_dotenv
from fastapi.testclient import TestClient

# Supply placeholders for required settings even on a checkout without .env.
if __name__ == "__main__":
    load_dotenv(Path(__file__).parents[1] / ".env.example")

from app.core.config import settings
from app.schemas import ResolvedMCPConnection, SearchSnippet
from app.services.mcp_connection_service import MCPConnectionService
from app.services.search_service import SearchService


async def resolve(token: str) -> ResolvedMCPConnection | None:
    if token not in ("onmcp_alice", "onmcp_bob"):
        return None
    user_id = 1 if token == "onmcp_alice" else 2
    return ResolvedMCPConnection(
        mcp_connection_id=user_id + 100,
        user_id=user_id,
        allowed_notebook_ids=[user_id],
        walkthrough_completed=True,
    )


def main() -> None:
    # Configure before importing the app, which constructs its auth provider.
    settings.WORKOS_AUTHKIT_DOMAIN = ""
    settings.SYNC_WORKER_IN_PROCESS = False
    from app.main import app

    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": "Bearer onmcp_alice",
    }
    with (
        patch.object(MCPConnectionService, "resolve_token", side_effect=resolve),
        patch.object(SearchService, "search", return_value=[
            SearchSnippet(snippet_id="example", page="Test", text="Found")
        ]) as search,
    ):
        with TestClient(app) as client:
            response = client.post("/mcp/", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18", "capabilities": {},
                    "clientInfo": {"name": "smoke", "version": "1"},
                },
            })
            assert response.status_code == 200, response.text
            assert "mcp-session-id" not in response.headers, "Server issued a session ID"
            assert response.headers["content-type"].startswith("application/json")
            headers["MCP-Protocol-Version"] = response.json()["result"]["protocolVersion"]

        with TestClient(app) as client:
            ready = client.post("/mcp/", headers=headers, json={
                "jsonrpc": "2.0", "method": "notifications/initialized",
            })
            assert ready.status_code == 202, ready.text
            listing = client.post("/mcp/", headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/list",
            })
            assert "onenote_search" in {t["name"] for t in listing.json()["result"]["tools"]}

        call = {
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {"name": "onenote_search", "arguments": {"query": "example"}},
        }
        with TestClient(app) as client:
            for name, scope in (("alice", [1]), ("bob", [2])):
                headers["Authorization"] = f"Bearer onmcp_{name}"
                reply = client.post("/mcp/", headers=headers, json=call)
                assert "mcp-session-id" not in reply.headers
                result = reply.json()["result"]
                assert not result["isError"], result
                assert json.loads(result["content"][0]["text"])[0]["text"] == "Found"
                assert search.await_args.kwargs["notebook_ids"] == scope

            headers["Authorization"] = "Bearer onmcp_invalid"
            assert client.post("/mcp/", headers=headers, json=call).status_code == 401
            assert search.await_count == 2
    print("Stateless MCP transport checks passed")


if __name__ == "__main__":
    main()
