import ssl

import certifi
from sqlalchemy import URL
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    POSTGRES_USER: str
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str = "127.0.0.1"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "onenote_mcp"

    POSTGRES_TLS: bool = False
    POSTGRES_POOLED: bool = False
    LAMBDA_COMPONENT: str = ""
    SYNC_WORKER_ALIAS: str = ""

    TOKEN_ENCRYPTION_KEY: str
    APP_SESSION_SECRET: str
    MICROSOFT_CLIENT_ID: str
    MICROSOFT_CLIENT_SECRET: str
    MICROSOFT_AUTHORITY: str
    MICROSOFT_REDIRECT_URI: str
    MICROSOFT_SCOPES: str
    FRONTEND_ORIGIN: str
    GOOGLE_CLOUD_VISION_API_KEY: str = ""
    MCP_SERVER_URL: str

    # WorkOS AuthKit — fronts the MCP server with OAuth 2.1 for web connectors
    # (claude.ai / ChatGPT). Left blank for local dev: when WORKOS_AUTHKIT_DOMAIN
    # is empty the MCP server falls back to the onmcp_ bearer path only. See
    # plans/mcp-oauth-web-clients.md.
    WORKOS_API_KEY: str = ""
    WORKOS_CLIENT_ID: str = ""
    WORKOS_AUTHKIT_DOMAIN: str = ""     # issuer; JWKS + AS metadata discovered from here
    SYNC_PAGE_WORKER_CONCURRENCY: int = 3
    SYNC_GRAPH_CONCURRENCY: int = 5
    # OneNote per-app-per-user request limits; graph_client enforces these per Microsoft
    # connection. The documented maxima are 120/min and 400/hr, but the per-image `$value`
    # route throttles below those, so the per-minute knob is set under the documented max
    # to stop 429s clustering at the window edge. Tuning direction is *down*, never up.
    SYNC_GRAPH_RATE_PER_MINUTE: int = 90
    SYNC_GRAPH_RATE_PER_HOUR: int = 400
    SYNC_GRAPH_BUDGET_IDLE_EVICT_S: float = 30 * 60
    SYNC_GRAPH_BUDGET_EVICT_INTERVAL_S: float = 60
    SYNC_VISION_CONCURRENCY: int = 10

    # PDF file-printout extraction (see plans/attachment-fetch-optimization.md). A PDF printout's
    # source file is fetched once and text is pulled locally with PyMuPDF; a page falls back to
    # Vision OCR only when its embedded text is shorter than the threshold (a figure/scan page).
    SYNC_PDF_OCR_TEXT_THRESHOLD: int = 50          # chars; below this a page is treated as figure-only
    SYNC_PDF_RENDER_DPI: int = 150                 # local render scale for OCR'd pages (probe default; not a tuned optimum)

    # Durable sync-job queue (Phase 2). The worker is the *single* Graph executor; these tune
    # how it drains `sync_jobs`. See plans/sync-rate-limit-fix-plan.md (single-executor invariant).
    # Run the sync worker *inside* the API process (as a lifespan task) instead of as a separate
    # `python -m sync.worker`. Lets a UI sync start almost immediately without a second process.
    # SINGLE-EXECUTOR INVARIANT: only safe when exactly one web replica runs AND you are NOT also
    # running the standalone worker or the cron — otherwise you get multiple Graph rate limiters and
    # the 429 storm returns. Keep this False in multi-replica/production (use the dedicated worker
    # service there); enable it for single-process local dev. See plans/sync-rate-limit-fix-plan.md.
    SYNC_WORKER_IN_PROCESS: bool = False

    SYNC_WORKER_POLL_INTERVAL_S: float = 5.0   # idle sleep between empty claim attempts
    SYNC_JOB_LEASE_S: float = 120.0            # lease length; a crashed worker's jobs reap after this
    SYNC_JOB_HEARTBEAT_S: float = 30.0         # how often a running job refreshes its lease
    SYNC_JOB_MAX_ATTEMPTS: int = 5             # per-job retry budget before it is marked failed
    SYNC_JOB_RETRY_BASE_S: float = 30.0        # backoff base; delay = base * 2**(attempt-1) + jitter
    SYNC_JOB_RETRY_CAP_S: float = 900.0        # backoff ceiling
    SYNC_REAPER_INTERVAL_S: float = 60.0       # how often the worker sweeps for expired-lease orphans

    def postgres_connect_args(self) -> dict:
        if not self.POSTGRES_TLS:
            return {}
        # asyncpg's string verify-full mode expects ~/.postgresql/root.crt.
        # Lambda has no user profile. Use the packaged CA bundle and verify hostname.
        return {"ssl": ssl.create_default_context(cafile=certifi.where()), "timeout": 8}

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg", username=self.POSTGRES_USER, password=self.POSTGRES_PASSWORD,
            host=self.POSTGRES_HOST, port=self.POSTGRES_PORT, database=self.POSTGRES_DB,
        )


settings = Settings()  # type: ignore[call-arg]
