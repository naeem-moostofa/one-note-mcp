"""A wake-up is only a hint. The committed pending row is the durable request."""

import asyncio
import json

from app.core.config import settings
from app.core.exceptions import AppError


class DispatchError(AppError):
    status_code = 503


def require_worker():
    if settings.LAMBDA_COMPONENT == "api" and not settings.SYNC_WORKER_ALIAS:
        raise DispatchError("Synchronization is paused.")


def _dispatch():
    import boto3
    from botocore.config import Config

    client = boto3.client(
        "lambda", config=Config(connect_timeout=2, read_timeout=3, retries={"total_max_attempts": 2})
    )
    response = client.invoke(
        FunctionName=settings.SYNC_WORKER_ALIAS,
        InvocationType="Event",
        Payload=b'{"action":"drain"}',
    )
    if response["StatusCode"] != 202:
        raise RuntimeError


async def wake_worker():
    if settings.LAMBDA_COMPONENT != "api":
        return
    try:
        await asyncio.to_thread(_dispatch)
    except Exception:
        print(json.dumps({"event": "worker_dispatch_failed"}), flush=True)
        raise DispatchError("Sync saved. Retry to wake the worker.") from None
