"""Read failures before a public write. An uncertain write never enters this path."""

import math
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

import httpx

from homebrew_harness.execution.model_gateway import ModelDeadlineExceeded
from homebrew_harness.platforms.http import RemoteFailure
from homebrew_harness.services.action_runtime import preflight_failure


def transient_read(error):
    if isinstance(error, RemoteFailure):
        headers = {k.lower(): v for k, v in error.headers.items()}
        return (error.status in {408, 429} or 500 <= error.status < 600
                or error.status == 403 and ("retry-after" in headers
                                            or headers.get("x-ratelimit-remaining") == "0"))
    return isinstance(error, (TimeoutError, ConnectionError, ModelDeadlineExceeded,
                              httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError))


def retry_at(error, now):
    """Respect platform throttling without interpreting a plain 403 as a rate limit."""
    headers = {k.lower(): v for k, v in getattr(error, "headers", {}).items()}
    until = now + 30 if getattr(error, "status", None) in {403, 429} else now
    if "retry-after" in headers:
        value = headers["retry-after"]
        try:
            try:
                when = now + float(value)
            except ValueError:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                when = date.timestamp()
            if math.isfinite(when):
                until = max(until, when)
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if headers.get("x-ratelimit-remaining") == "0":
        try:
            reset = float(headers.get("x-ratelimit-reset", 0))
            if math.isfinite(reset):
                until = max(until, reset)
        except (ValueError, TypeError, OverflowError):
            pass
    return min(until, now + 86400)


def read_failure(action, error):
    value = preflight_failure(action, error)
    now = time.time()
    value["last_preflight_at"] = now
    if transient_read(error):
        value["next_attempt"] = max(value["next_attempt"], retry_at(error, now))
        value.update(state="queued", finished_at=None)
    else:
        value.update(state="failed", authorization=None, next_attempt=0)
    return value
