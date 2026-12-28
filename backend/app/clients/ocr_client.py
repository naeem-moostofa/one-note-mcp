"""Google Cloud Vision OCR over the REST API.

Uses plain `httpx` rather than `google-cloud-vision`: the generated client pulls in grpcio and the
protobuf/proto-plus stack for ~19 MB of resident memory, to make one API-key-authenticated call
that REST serves identically. See plans/railway-cost-investigation.md.
"""

import asyncio
import base64
from functools import lru_cache
from typing import Any

import httpx

from app.core.config import settings

_VISION_TIMEOUT_SECONDS = 60
_VISION_ENDPOINT = "https://vision.googleapis.com/v1/images:annotate"


class OCRClient:
    def __init__(self) -> None:
        self._http = httpx.Client(timeout=_VISION_TIMEOUT_SECONDS)
        # OCRClient is a process singleton (get_ocr_client is lru_cached), so this instance
        # semaphore is process-wide — matching Google Vision's per-project quota.
        self._semaphore = asyncio.Semaphore(settings.SYNC_VISION_CONCURRENCY)

    async def run_ocr_async(self, image_bytes: bytes) -> str:
        """Async wrapper: cap concurrent OCR calls and offload the blocking request.

        The semaphore is acquired on the event loop (asyncio.Semaphore is not thread-safe);
        only the blocking run_ocr runs in a worker thread."""
        async with self._semaphore:
            return await asyncio.to_thread(self.run_ocr, image_bytes)

    def run_ocr(self, image_bytes: bytes) -> str:
        """Run DOCUMENT_TEXT_DETECTION on a composite page image (slides + ink overlay)."""
        if not settings.GOOGLE_CLOUD_VISION_API_KEY:
            raise RuntimeError("Vision is not configured")
        payload = {
            "requests": [
                {
                    "image": {"content": base64.b64encode(image_bytes).decode()},
                    "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                }
            ]
        }
        http_response = self._http.post(
            _VISION_ENDPOINT,
            params={"key": settings.GOOGLE_CLOUD_VISION_API_KEY},
            json=payload,
        )
        if http_response.status_code != httpx.codes.OK:
            raise RuntimeError(f"Vision API error: HTTP {http_response.status_code} {http_response.text[:200]}")

        annotation: dict[str, Any] = http_response.json()["responses"][0]
        error = annotation.get("error")
        if error and error.get("message"):
            raise RuntimeError(f"Vision API error: {error['message']}")
        # fullTextAnnotation is omitted entirely when Vision finds no text — the gRPC client
        # returned an empty proto here, so keep returning "" rather than raising.
        return annotation.get("fullTextAnnotation", {}).get("text", "").strip()


@lru_cache
def get_ocr_client() -> OCRClient:
    return OCRClient()
