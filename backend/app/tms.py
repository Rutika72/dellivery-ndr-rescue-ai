"""Read-only TMS client. Response schemas require sandbox verification."""

from __future__ import annotations

import logging
import math
import os
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import quote, urlsplit

import httpx


_in_tms_request: ContextVar[bool] = ContextVar("in_tms_request", default=False)


class _SuppressTMSHttpLogs(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _in_tms_request.get()


_http_log_filter = _SuppressTMSHttpLogs()
for _logger_name in (
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_logger_name).addFilter(_http_log_filter)


class TMSConfigurationError(ValueError):
    """The TMS client configuration is missing or invalid."""


class TMSError(RuntimeError):
    """A TMS request or response could not be processed."""


@dataclass(frozen=True)
class TMSConfig:
    base_url: str
    api_key: str = field(repr=False)
    connect_timeout_seconds: float = 5.0
    request_timeout_seconds: float = 15.0
    max_attempts: int = 3
    max_retry_wait_seconds: float = 60.0

    def __post_init__(self) -> None:
        try:
            url = urlsplit(self.base_url)
            valid_port = url.port is None or 1 <= url.port <= 65535
        except ValueError:
            url = None
            valid_port = False
        if url is None:
            raise TMSConfigurationError("Invalid TMS_BASE_URL")
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not valid_port
            or any(ord(char) <= 32 or ord(char) > 126 for char in self.base_url)
        ):
            raise TMSConfigurationError("TMS_BASE_URL must be an HTTPS URL without credentials, query, or fragment")
        if not self.api_key or any(ord(char) < 33 or ord(char) > 126 for char in self.api_key):
            raise TMSConfigurationError("TMS_API_KEY must be a non-empty bearer token without whitespace")
        for value in (self.connect_timeout_seconds, self.request_timeout_seconds):
            if not math.isfinite(value) or value <= 0:
                raise TMSConfigurationError("TMS timeouts must be positive finite numbers")
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            raise TMSConfigurationError("TMS_MAX_ATTEMPTS must be a positive integer")
        if not math.isfinite(self.max_retry_wait_seconds) or not 0 < self.max_retry_wait_seconds <= 3600:
            raise TMSConfigurationError("TMS_MAX_RETRY_WAIT_SECONDS must be between 0 and 3600 seconds")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> TMSConfig:
        source = os.environ if env is None else env
        try:
            values = (
                float(source.get("TMS_CONNECT_TIMEOUT_SECONDS", "5")),
                float(source.get("TMS_REQUEST_TIMEOUT_SECONDS", "15")),
                int(source.get("TMS_MAX_ATTEMPTS", "3")),
                float(source.get("TMS_MAX_RETRY_WAIT_SECONDS", "60")),
            )
        except ValueError:
            values = None
        if values is None:
            raise TMSConfigurationError("Invalid TMS timeout, retry wait, or attempt count")
        connect_timeout, request_timeout, max_attempts, max_retry_wait = values
        return cls(
            base_url=source.get("TMS_BASE_URL", ""),
            api_key=source.get("TMS_API_KEY", ""),
            connect_timeout_seconds=connect_timeout,
            request_timeout_seconds=request_timeout,
            max_attempts=max_attempts,
            max_retry_wait_seconds=max_retry_wait,
        )


class _RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: deque[float] = deque()
        self._blocked_until = 0.0

    def acquire(self, max_retry_wait_seconds: float) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._requests and self._requests[0] <= now - 60:
                    self._requests.popleft()
                window_wait = self._requests[0] + 60 - now if len(self._requests) >= 30 else 0
                retry_wait = max(0.0, self._blocked_until - now)
                if retry_wait > max_retry_wait_seconds:
                    raise TMSError("TMS retry wait exceeds configured maximum")
                wait = max(retry_wait, window_wait)
                if wait <= 0:
                    self._requests.append(now)
                    return
            time.sleep(wait)

    def defer(self, seconds: float) -> None:
        with self._lock:
            self._blocked_until = max(self._blocked_until, time.monotonic() + seconds)


_limiters: dict[str, _RateLimiter] = {}
_limiters_lock = threading.Lock()


def _limiter_for(api_key: str) -> _RateLimiter:
    with _limiters_lock:
        if api_key not in _limiters:
            _limiters[api_key] = _RateLimiter()
        return _limiters[api_key]


def _retry_after_seconds(value: str | None) -> float:
    if value is None:
        raise TMSError("TMS rate limit response is missing Retry-After")
    value = value.strip()
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        retry_at = None
    if retry_at is None or retry_at.tzinfo is None:
        raise TMSError("TMS rate limit response has invalid Retry-After")
    return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())


def _backoff_seconds(attempt: int) -> float:
    return random.uniform(0.0, min(30.0, 2.0 ** min(attempt - 1, 5)))


class TMSClient:
    """Reusable, synchronous read client; rate limiting is shared per process and key."""

    def __init__(self, config: TMSConfig, *, transport: httpx.BaseTransport | None = None) -> None:
        self._config = config
        self._limiter = _limiter_for(config.api_key)
        self._http = httpx.Client(
            base_url=config.base_url.rstrip("/") + "/",
            headers={"Authorization": f"Bearer {config.api_key}"},
            timeout=httpx.Timeout(config.request_timeout_seconds, connect=config.connect_timeout_seconds),
            transport=transport,
            follow_redirects=False,
        )

    def __enter__(self) -> TMSClient:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def close(self) -> None:
        failed = False
        log_context = _in_tms_request.set(True)
        try:
            self._http.close()
        except (httpx.RequestError, OSError):
            failed = True
        finally:
            _in_tms_request.reset(log_context)
        if failed:
            raise TMSError("TMS client close failed")

    def _get(self, path: str, *, params: Mapping[str, str | int] | None = None) -> object:
        for attempt in range(1, self._config.max_attempts + 1):
            self._limiter.acquire(self._config.max_retry_wait_seconds)
            failure: str | None = None
            response: httpx.Response | None = None
            log_context = _in_tms_request.set(True)
            try:
                response = self._http.get(path, params=params)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
                failure = "transient"
            except httpx.RequestError:
                failure = "request"
            finally:
                _in_tms_request.reset(log_context)

            if failure == "transient":
                if attempt == self._config.max_attempts:
                    raise TMSError("TMS request failed after transient network errors")
                time.sleep(min(self._config.max_retry_wait_seconds, _backoff_seconds(attempt)))
                continue
            if failure == "request":
                raise TMSError("TMS request failed")
            if response is None:
                raise TMSError("TMS request returned no response")

            if response.status_code == 429:
                delay = _retry_after_seconds(response.headers.get("Retry-After"))
                if delay > self._config.max_retry_wait_seconds:
                    self._limiter.defer(delay)
                    raise TMSError("TMS retry wait exceeds configured maximum")
                jitter = min(_backoff_seconds(attempt), self._config.max_retry_wait_seconds - delay)
                self._limiter.defer(delay + jitter)
                if attempt == self._config.max_attempts:
                    raise TMSError("TMS rate limit exceeded after retries")
                continue
            if 500 <= response.status_code <= 599:
                if attempt == self._config.max_attempts:
                    raise TMSError(f"TMS request failed after retries (HTTP {response.status_code})")
                time.sleep(min(self._config.max_retry_wait_seconds, _backoff_seconds(attempt)))
                continue
            if not 200 <= response.status_code < 300:
                raise TMSError(f"TMS request failed (HTTP {response.status_code})")
            try:
                body = response.json()
            except ValueError:
                valid_json = False
            else:
                valid_json = True
            if not valid_json:
                raise TMSError("TMS returned invalid JSON")
            return body
        raise AssertionError("unreachable")

    def get_ndr_page(
        self,
        *,
        page: int = 1,
        per_page: int = 50,
        status: str | None = None,
        awb: str | None = None,
    ) -> object:
        if isinstance(page, bool) or not isinstance(page, int) or page < 1:
            raise ValueError("page must be a positive integer")
        if isinstance(per_page, bool) or not isinstance(per_page, int) or per_page < 1:
            raise ValueError("per_page must be a positive integer")
        if status is not None and status not in ("open", "closed"):
            raise ValueError("status must be open or closed")
        params: dict[str, str | int] = {"page": page, "per_page": per_page}
        if status is not None:
            params["status"] = status
        if awb is not None:
            if not awb.strip():
                raise ValueError("awb must not be empty")
            params["awb"] = awb
        return self._get("v1/ndr", params=params)

    def iter_ndr_pages(
        self,
        next_page: Callable[[object], int | None],
        *,
        per_page: int = 50,
        status: str | None = None,
        awb: str | None = None,
    ) -> Iterator[object]:
        """Yield opaque pages; caller supplies a schema-verified next-page parser."""
        page = 1
        seen: set[int] = set()
        while True:
            if page in seen:
                raise TMSError("TMS pagination repeated a page")
            seen.add(page)
            result = self.get_ndr_page(page=page, per_page=per_page, status=status, awb=awb)
            following = next_page(result)
            if following is not None and (
                isinstance(following, bool) or not isinstance(following, int) or following < 1
            ):
                raise TMSError("TMS pagination parser returned an invalid page")
            yield result
            if following is None:
                return
            page = following

    def get_shipment(self, awb: str) -> object:
        if not awb.strip() or awb in (".", "..") or any(ord(char) < 32 or ord(char) == 127 for char in awb):
            raise ValueError("awb must be a non-empty path segment without control characters")
        return self._get("v1/shipments/" + quote(awb, safe=""))
