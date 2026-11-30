import asyncio
from datetime import UTC, datetime

import httpx

from pythonproject9.schemas.monitoring import HttpHealthSnapshot


async def probe_http_health(
    target: str, url: str, *, timeout_seconds: float | None = None,
) -> HttpHealthSnapshot:
    status_code = None
    error = None
    try:
        async with asyncio.timeout(timeout_seconds):
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
                async with client.stream("GET", url) as response:
                    status_code = response.status_code
    except (TimeoutError, httpx.TimeoutException):
        status_code, error = None, "timeout"
    except httpx.HTTPError:
        status_code, error = None, "connection"
    return HttpHealthSnapshot(
        target=target, collected_at=datetime.now(UTC), status_code=status_code, error=error,
    )
