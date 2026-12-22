from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
from pathlib import Path
import traceback
from types import SimpleNamespace

import httpx
import pytest

from app import tms
from app.tms import TMSClient, TMSConfig, TMSConfigurationError, TMSError


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def isolate_limiter_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tms, "_limiters", {})


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(tms, "time", SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep))
    monkeypatch.setattr(tms.random, "uniform", lambda _low, _high: 0.5)
    return fake


@pytest.fixture
def config() -> TMSConfig:
    return TMSConfig(
        base_url="https://tms.example.test",
        api_key="synthetic-test-token",
        connect_timeout_seconds=2,
        request_timeout_seconds=7,
    )


def test_env_configuration_and_secret_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMS_BASE_URL", "https://tms.example.test")
    monkeypatch.setenv("TMS_API_KEY", "synthetic-test-token")
    monkeypatch.setenv("TMS_CONNECT_TIMEOUT_SECONDS", "1.5")
    monkeypatch.setenv("TMS_REQUEST_TIMEOUT_SECONDS", "8")
    monkeypatch.setenv("TMS_MAX_ATTEMPTS", "4")
    monkeypatch.setenv("TMS_MAX_RETRY_WAIT_SECONDS", "25")
    settings = TMSConfig.from_env()
    assert settings.connect_timeout_seconds == 1.5
    assert settings.request_timeout_seconds == 8
    assert settings.max_attempts == 4
    assert settings.max_retry_wait_seconds == 25
    assert "synthetic-test-token" not in repr(settings)


def test_dotenv_is_not_loaded_implicitly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text(
        "TMS_BASE_URL=https://tms.example.test\nTMS_API_KEY=synthetic-test-token\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("TMS_BASE_URL", raising=False)
    monkeypatch.delenv("TMS_API_KEY", raising=False)
    with pytest.raises(TMSConfigurationError):
        TMSConfig.from_env()


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"TMS_BASE_URL": "https://tms.example.test"},
        {"TMS_BASE_URL": "http://tms.example.test", "TMS_API_KEY": "test"},
        {"TMS_BASE_URL": "https://user:pass@tms.example.test", "TMS_API_KEY": "test"},
        {"TMS_BASE_URL": "https://tms.example.test?token=secret", "TMS_API_KEY": "test"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "invalid token"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_REQUEST_TIMEOUT_SECONDS": "nan"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_CONNECT_TIMEOUT_SECONDS": "0"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_MAX_ATTEMPTS": "0"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_MAX_ATTEMPTS": "bad"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_MAX_RETRY_WAIT_SECONDS": "0"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_MAX_RETRY_WAIT_SECONDS": "inf"},
        {"TMS_BASE_URL": "https://tms.example.test", "TMS_API_KEY": "test", "TMS_MAX_RETRY_WAIT_SECONDS": "3601"},
    ],
)
def test_invalid_configuration_is_rejected(values: dict[str, str]) -> None:
    with pytest.raises(TMSConfigurationError) as error:
        TMSConfig.from_env(values)
    assert "secret" not in str(error.value)


def test_authenticated_ndr_and_shipment_requests(config: TMSConfig) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"synthetic": True})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        assert client.get_ndr_page(page=2, per_page=20, status="open", awb="sample-awb") == {"synthetic": True}
        assert client.get_shipment("sample-awb") == {"synthetic": True}

    assert [request.url.path for request in requests] == ["/v1/ndr", "/v1/shipments/sample-awb"]
    assert dict(requests[0].url.params) == {"page": "2", "per_page": "20", "status": "open", "awb": "sample-awb"}
    assert all(request.headers["Authorization"] == "Bearer synthetic-test-token" for request in requests)
    assert requests[0].extensions["timeout"] == {"connect": 2, "read": 7, "write": 7, "pool": 7}


def test_transient_errors_retry_with_backoff(config: TMSConfig, clock: FakeClock) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ReadTimeout("synthetic timeout", request=request)
        if attempts == 2:
            return httpx.Response(500)
        return httpx.Response(200, json={"synthetic": True})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        assert client.get_shipment("sample-awb") == {"synthetic": True}
    assert attempts == 3
    assert clock.sleeps == [0.5, 0.5]


def test_retry_backoff_increases_with_jitter(
    config: TMSConfig, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    jitter_limits: list[float] = []
    attempts = 0

    def jitter(_low: float, high: float) -> float:
        jitter_limits.append(high)
        return high / 2

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(500 if attempts < 3 else 200, json={})

    monkeypatch.setattr(tms.random, "uniform", jitter)
    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        client.get_ndr_page()
    assert jitter_limits == [1, 2]
    assert clock.sleeps == [0.5, 1]


def test_timeout_exhaustion_is_explicit_and_does_not_leak(config: TMSConfig, clock: FakeClock) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectTimeout("synthetic-test-token private-data", request=request)

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMSError, match="transient network errors") as error:
            client.get_shipment("sample-awb")
    assert attempts == 3
    assert len(clock.sleeps) == 2
    assert "synthetic-test-token" not in str(error.value)
    assert "private-data" not in str(error.value)
    assert error.value.__context__ is None


def test_sensitive_values_are_not_logged_during_request(caplog: pytest.LogCaptureFixture) -> None:
    key = "SYNTHETIC_SECRET_MARKER"
    awb = "SYNTHETIC_AWB_MARKER"

    def handler(request: httpx.Request) -> httpx.Response:
        logging.getLogger("httpcore.connection").debug(
            "request %s authorization %s", request.url, request.headers["Authorization"]
        )
        return httpx.Response(200, json={})

    with caplog.at_level(logging.DEBUG):
        with TMSClient(TMSConfig("https://tms.example.test", key), transport=httpx.MockTransport(handler)) as client:
            client.get_shipment(awb)
            client.get_ndr_page(awb=awb)
    assert key not in caplog.text
    assert awb not in caplog.text
    assert "Bearer" not in caplog.text


def test_log_suppression_is_scoped_to_the_current_request(caplog: pytest.LogCaptureFixture) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(logging.getLogger("httpx").info, "unrelated safe message").result()
        return httpx.Response(200, json={})

    with caplog.at_level(logging.INFO):
        with TMSClient(
            TMSConfig("https://tms.example.test", "synthetic-test-token"),
            transport=httpx.MockTransport(handler),
        ) as client:
            client.get_shipment("SYNTHETIC_AWB_MARKER")
    assert "unrelated safe message" in caplog.text
    assert "SYNTHETIC_AWB_MARKER" not in caplog.text


def test_close_suppresses_transport_logs_and_sanitizes_errors(caplog: pytest.LogCaptureFixture) -> None:
    key = "SYNTHETIC_SECRET_MARKER"
    awb = "SYNTHETIC_AWB_MARKER"

    class LoggingTransport(httpx.MockTransport):
        def close(self) -> None:
            logging.getLogger("httpcore.connection").debug("Authorization: Bearer %s; shipment %s", key, awb)
            raise httpx.CloseError(f"{key} {awb}")

    client = TMSClient(
        TMSConfig("https://tms.example.test", key),
        transport=LoggingTransport(lambda _request: httpx.Response(200, json={})),
    )
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(TMSError, match="close failed") as error:
            client.close()
    assert error.value.__context__ is None
    rendered = "".join(traceback.format_exception(error.value))
    for marker in (key, awb, "Bearer"):
        assert marker not in rendered
        assert marker not in caplog.text


def test_sensitive_transport_exception_has_no_context_or_traceback_leak(
    clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    key = "SYNTHETIC_SECRET_MARKER"
    awb = "SYNTHETIC_AWB_MARKER"

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"{key} {awb} {request.headers['Authorization']}", request=request)

    settings = TMSConfig("https://tms.example.test", key, max_attempts=1)
    with caplog.at_level(logging.DEBUG), TMSClient(settings, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMSError) as error:
            client.get_shipment(awb)
    rendered = "".join(traceback.format_exception(error.value))
    assert error.value.__context__ is None
    for marker in (key, awb, "Bearer"):
        assert marker not in rendered
        assert marker not in caplog.text


def test_non_transient_transport_error_is_sanitized_without_retry() -> None:
    key = "SYNTHETIC_SECRET_MARKER"
    awb = "SYNTHETIC_AWB_MARKER"
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.RequestError(f"{key} {awb}", request=request)

    with TMSClient(TMSConfig("https://tms.example.test", key), transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMSError, match="TMS request failed") as error:
            client.get_shipment(awb)
    assert calls == 1
    assert error.value.__context__ is None
    assert key not in str(error.value)
    assert awb not in str(error.value)


def test_invalid_config_and_json_do_not_chain_sensitive_values(config: TMSConfig) -> None:
    with pytest.raises(TMSConfigurationError) as error:
        TMSConfig.from_env({"TMS_CONNECT_TIMEOUT_SECONDS": "SYNTHETIC_SECRET_MARKER"})
    assert error.value.__context__ is None
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, text="SYNTHETIC_SECRET_MARKER"))
    with TMSClient(config, transport=transport) as client:
        with pytest.raises(TMSError) as response_error:
            client.get_ndr_page()
    assert response_error.value.__context__ is None


def test_429_waits_for_retry_after_and_shares_cooldown(config: TMSConfig, clock: FakeClock) -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "10"})
        return httpx.Response(200, json={"synthetic": True})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as first:
        with TMSClient(config, transport=httpx.MockTransport(handler)) as second:
            assert first._limiter is second._limiter
            assert first.get_ndr_page() == {"synthetic": True}
            assert second.get_ndr_page() == {"synthetic": True}
    assert clock.sleeps == [10.5]
    assert attempts == 3


def test_429_cooldown_applies_to_another_client_after_exhaustion(clock: FakeClock) -> None:
    config = TMSConfig("https://tms.example.test", "synthetic-test-token", max_attempts=1)
    limited = httpx.MockTransport(lambda _request: httpx.Response(429, headers={"Retry-After": "8"}))
    success = httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    with TMSClient(config, transport=limited) as first, TMSClient(config, transport=success) as second:
        with pytest.raises(TMSError, match="rate limit"):
            first.get_ndr_page()
        second.get_ndr_page()
    assert clock.sleeps == [8.5]


@pytest.mark.parametrize("header", [None, "not-a-delay", "-1"])
def test_invalid_retry_after_fails_explicitly(config: TMSConfig, header: str | None) -> None:
    headers = {"Retry-After": header} if header is not None else {}
    with TMSClient(config, transport=httpx.MockTransport(lambda _request: httpx.Response(429, headers=headers))) as client:
        with pytest.raises(TMSError, match="Retry-After") as error:
            client.get_ndr_page()
    assert error.value.__context__ is None


def test_retry_after_http_date(monkeypatch: pytest.MonkeyPatch) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2030, 1, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(tms, "datetime", FixedDateTime)
    assert tms._retry_after_seconds("Tue, 01 Jan 2030 00:00:10 GMT") == 10


@pytest.mark.parametrize("header", ["9" * 100, "9" * 400, "Fri, 31 Dec 9999 23:59:59 GMT"])
def test_retry_after_over_limit_fails_without_early_retry_or_unbounded_wait(
    header: str, clock: FakeClock
) -> None:
    config = TMSConfig("https://tms.example.test", "synthetic-test-token", max_retry_wait_seconds=5)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": header})

    transport = httpx.MockTransport(handler)
    with TMSClient(config, transport=transport) as first, TMSClient(config, transport=transport) as second:
        with pytest.raises(TMSError, match="exceeds configured maximum"):
            first.get_ndr_page()
        with pytest.raises(TMSError, match="exceeds configured maximum"):
            second.get_ndr_page()
    assert calls == 1
    assert clock.sleeps == []


def test_excessive_finite_cooldown_can_be_retried_after_enough_time(clock: FakeClock) -> None:
    config = TMSConfig("https://tms.example.test", "synthetic-test-token", max_retry_wait_seconds=5)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "8"}) if calls == 1 else httpx.Response(200, json={})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMSError, match="exceeds configured maximum"):
            client.get_ndr_page()
        clock.sleep(3)
        client.get_ndr_page()
    assert clock.sleeps == [3, 5]
    assert calls == 2


def test_retry_after_date_within_limit_is_honored(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return datetime(2030, 1, 1, tzinfo=timezone.utc)

    monkeypatch.setattr(tms, "datetime", FixedDateTime)
    count = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(429, headers={"Retry-After": "Tue, 01 Jan 2030 00:00:10 GMT"})
        return httpx.Response(200, json={})

    with TMSClient(TMSConfig("https://tms.example.test", "synthetic-test-token"), transport=httpx.MockTransport(handler)) as client:
        client.get_ndr_page()
    assert clock.sleeps == [10.5]


def test_retry_after_within_limit_caps_jitter_without_retrying_early(clock: FakeClock) -> None:
    config = TMSConfig("https://tms.example.test", "synthetic-test-token", max_retry_wait_seconds=10)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "10"}) if calls == 1 else httpx.Response(200, json={})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        client.get_ndr_page()
    assert clock.sleeps == [10]


def test_transient_backoff_respects_maximum_wait(clock: FakeClock, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tms.random, "uniform", lambda _low, high: high)
    config = TMSConfig("https://tms.example.test", "synthetic-test-token", max_retry_wait_seconds=0.25)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(500 if calls < 3 else 200, json={})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        client.get_ndr_page()
    assert clock.sleeps == [0.25, 0.25]


def test_server_error_retry_exhaustion_is_controlled(config: TMSConfig, clock: FakeClock) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, text="SYNTHETIC_PRIVATE_RESPONSE")

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TMSError, match="HTTP 503") as error:
            client.get_ndr_page()
    assert calls == 3
    assert "SYNTHETIC_PRIVATE_RESPONSE" not in str(error.value)
    assert error.value.__context__ is None
    assert len(clock.sleeps) == 2


def test_rate_limit_is_shared_per_key_across_clients(config: TMSConfig, clock: FakeClock) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    with TMSClient(config, transport=transport) as first, TMSClient(config, transport=transport) as second:
        for _ in range(15):
            first.get_ndr_page()
            second.get_ndr_page()
        second.get_ndr_page()
    assert clock.sleeps == [60]


def test_shared_rate_limit_with_concurrent_clients(config: TMSConfig, clock: FakeClock) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    with TMSClient(config, transport=transport) as first, TMSClient(config, transport=transport) as second:
        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(lambda index: (first if index % 2 else second).get_ndr_page(), range(30)))
        first.get_ndr_page()
    assert clock.sleeps == [60]


def test_different_keys_have_independent_limits(clock: FakeClock) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    first_config = TMSConfig("https://tms.example.test", "synthetic-key-one")
    second_config = TMSConfig("https://tms.example.test", "synthetic-key-two")
    with TMSClient(first_config, transport=transport) as first, TMSClient(second_config, transport=transport) as second:
        for _ in range(30):
            first.get_ndr_page()
        second.get_ndr_page()
    assert clock.sleeps == []


def synthetic_next_page(page: object) -> int | None:
    # Synthetic test envelope: neither field location nor value type is verified.
    assert isinstance(page, dict)
    value = page["next_page"]
    assert value is None or type(value) is int
    return value


def test_pagination_uses_supplied_parser_until_none(config: TMSConfig) -> None:
    requested_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        requested_pages.append(page)
        # These objects are synthetic fixtures, not a claim about the API schema.
        return httpx.Response(200, json={"next_page": 2 if page == "1" else None})

    with TMSClient(config, transport=httpx.MockTransport(handler)) as client:
        pages = list(client.iter_ndr_pages(synthetic_next_page, status="closed"))
    assert pages == [{"next_page": 2}, {"next_page": None}]
    assert requested_pages == ["1", "2"]


def test_pagination_rejects_repeated_or_invalid_page(config: TMSConfig) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    with TMSClient(config, transport=transport) as client:
        with pytest.raises(TMSError, match="repeated"):
            list(client.iter_ndr_pages(lambda _body: 1))
        with pytest.raises(TMSError, match="invalid page"):
            list(client.iter_ndr_pages(lambda _body: 0))


def test_non_transient_status_and_invalid_json_fail_without_response_body(config: TMSConfig) -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(401, text="synthetic-private-data"))
    with TMSClient(config, transport=transport) as client:
        with pytest.raises(TMSError, match="HTTP 401") as error:
            client.get_shipment("sample-awb")
    assert "synthetic-private-data" not in str(error.value)

    transport = httpx.MockTransport(lambda _request: httpx.Response(200, text="not JSON"))
    with TMSClient(config, transport=transport) as client:
        with pytest.raises(TMSError, match="invalid JSON"):
            client.get_ndr_page()


def test_shipment_rejects_path_navigation(config: TMSConfig) -> None:
    transport = httpx.MockTransport(lambda _request: pytest.fail("No request should be sent"))
    with TMSClient(config, transport=transport) as client:
        with pytest.raises(ValueError):
            client.get_shipment("..")
