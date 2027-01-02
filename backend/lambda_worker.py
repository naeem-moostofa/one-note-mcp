"""Entry point for the bounded queue drain."""

import asyncio

from lambda_config import configure

configure("worker")

from sync.drain import drain

_loop = asyncio.new_event_loop()


def handler(event, context):
    try:
        return _loop.run_until_complete(drain(event, context))
    except Exception as exc:
        # Failure destinations receive the exception. Do not include DB/HTTP details.
        raise RuntimeError(f"Sync drain failed ({type(exc).__name__})") from None
