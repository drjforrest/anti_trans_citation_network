"""Shared HTTP helpers: retry/backoff and structured logging.

Implements F-EX-03 (logging of every API call) and F-EX-04
(exponential backoff on 429/503, max 5 retries).
"""

from __future__ import annotations

import time
from typing import Any

import httpx
from loguru import logger

MAX_RETRIES = 5
BACKOFF_BASE_SECONDS = 2.0
RETRYABLE_STATUS = {429, 503}
DEFAULT_TIMEOUT = 30.0


def request_with_retry(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    stage: str = "extract",
) -> httpx.Response:
    """Issue a request with structured logging and exponential backoff."""
    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = client.request(method, url, params=params, json=json, timeout=DEFAULT_TIMEOUT)
            logger.bind(
                stage=stage,
                event_type="info",
                method=method,
                url=url,
                params=params,
                status=resp.status_code,
                size=len(resp.content),
                attempt=attempt,
            ).debug(f"{method} {url} -> {resp.status_code}")

            if resp.status_code in RETRYABLE_STATUS and attempt < MAX_RETRIES:
                delay = BACKOFF_BASE_SECONDS ** attempt
                logger.bind(stage=stage, event_type="warning").warning(
                    f"Retryable status {resp.status_code} on {url}; "
                    f"sleeping {delay:.1f}s (attempt {attempt}/{MAX_RETRIES})"
                )
                time.sleep(delay)
                continue
            return resp
        except (httpx.RequestError, httpx.TimeoutException) as exc:
            last_exc = exc
            delay = BACKOFF_BASE_SECONDS ** attempt
            logger.bind(stage=stage, event_type="warning").warning(
                f"Request error on {url}: {exc!r}; "
                f"sleeping {delay:.1f}s (attempt {attempt}/{MAX_RETRIES})"
            )
            time.sleep(delay)

    logger.bind(stage=stage, event_type="error").error(
        f"Giving up after {MAX_RETRIES} attempts on {url}: {last_exc!r}"
    )
    raise RuntimeError(f"HTTP failure after {MAX_RETRIES} retries: {url}") from last_exc
