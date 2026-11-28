from __future__ import annotations

import math
import time

import httpx

from . import __version__
from .models import VenueError


class Http:
    """Thin JSON GET client with retry/backoff on rate limits and transient errors."""

    def __init__(self, timeout: float = 30.0):
        self.client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": f"clause-cli/{__version__}", "Accept-Encoding": "gzip"},
        )

    def get_json(self, url: str, params: dict | None = None, retries: int = 4):
        for attempt in range(retries + 1):
            try:
                r = self.client.get(url, params=params)
            except httpx.RequestError:
                if attempt == retries:
                    raise
                time.sleep(2**attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(_retry_after(r.headers.get("retry-after"), attempt))
                continue
            r.raise_for_status()
            try:
                return r.json()
            except ValueError as e:
                raise VenueError(f"{r.request.url.host} returned invalid JSON (HTTP {r.status_code})") from e
        raise RuntimeError("unreachable")


def _retry_after(value: str | None, attempt: int) -> float:
    try:
        wait = float(value) if value else float(2**attempt)
    except ValueError:
        wait = float(2**attempt)
    if math.isnan(wait):
        wait = float(2**attempt)
    return max(0.0, min(wait, 30.0))
