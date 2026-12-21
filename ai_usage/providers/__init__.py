"""Provider registry and parallel aggregator with short-lived in-memory caching."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from typing import Any, Callable

from ..models import ProviderStatus
from ..utils import utc_now_iso
from .alibaba import fetch_alibaba_usage
from .anthropic import fetch_anthropic_usage
from .google import fetch_google_usage
from .grok import fetch_grok_usage
from .openrouter import fetch_openrouter_usage
from .tencent import fetch_tencent_usage

PROVIDERS: list[tuple[str, Callable[[], ProviderStatus]]] = [
    ("alibaba", fetch_alibaba_usage),
    ("tencent", fetch_tencent_usage),
    ("google", fetch_google_usage),
    ("grok", fetch_grok_usage),
    ("anthropic", fetch_anthropic_usage),
    ("openrouter", fetch_openrouter_usage),
]

_CACHE_LOCK = threading.Lock()
_CACHE_DATA: dict[str, Any] | None = None
_CACHE_AT: float = 0.0
DEFAULT_CACHE_TTL = 45.0


def invalidate_cache() -> None:
    global _CACHE_DATA, _CACHE_AT
    with _CACHE_LOCK:
        _CACHE_DATA = None
        _CACHE_AT = 0.0


def fetch_all_usage(*, refresh: bool = False, cache_ttl: float = DEFAULT_CACHE_TTL) -> dict[str, Any]:
    global _CACHE_DATA, _CACHE_AT
    now = time.monotonic()
    if not refresh and cache_ttl > 0:
        with _CACHE_LOCK:
            if _CACHE_DATA is not None and (now - _CACHE_AT) < cache_ttl:
                return _CACHE_DATA

    results: dict[str, ProviderStatus] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
        futures = {pool.submit(fn): pid for pid, fn in PROVIDERS}
        for fut in concurrent.futures.as_completed(futures):
            pid = futures[fut]
            try:
                results[pid] = fut.result()
            except Exception as exc:
                results[pid] = ProviderStatus(
                    id=pid,
                    name=pid.title(),
                    status="error",
                    updated_at=utc_now_iso(),
                    error=str(exc),
                )

    ordered = [results[pid].to_dict() for pid, _ in PROVIDERS]
    payload = {
        "generated_at": utc_now_iso(),
        "providers": ordered,
    }
    with _CACHE_LOCK:
        _CACHE_DATA = payload
        _CACHE_AT = time.monotonic()
    return payload
