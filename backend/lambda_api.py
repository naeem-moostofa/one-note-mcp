"""API Gateway HTTP API v2. Mangum drives both nested lifespans on every call."""

import json
from time import perf_counter

from lambda_config import configure

configure("api")

from mangum import Mangum

from app.main import app

_adapter = Mangum(app, lifespan="on")


def handler(event, context):
    # Trust the gateway's domain over client-supplied forwarding headers.
    headers = {k.lower(): v for k, v in event["headers"].items()}
    headers["host"] = event["requestContext"]["domainName"]
    headers["x-forwarded-proto"] = "https"
    started = perf_counter()
    try:
        response = _adapter({**event, "headers": headers}, context)
    except Exception as exc:
        raise RuntimeError(f"API request failed ({type(exc).__name__})") from None
    print(
        json.dumps(
            {
                "event": "api_request",
                "status": response["statusCode"],
                "duration_ms": round(1000 * (perf_counter() - started)),
            }
        ),
        flush=True,
    )
    return response
