from __future__ import annotations

import importlib.util
import json
import socket
from pathlib import Path

import httpx
import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "create_sandbox_tenant.py"
spec = importlib.util.spec_from_file_location("create_sandbox_tenant", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def reject_connection(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Tests must not open network connections")

    monkeypatch.setattr(socket.socket, "connect", reject_connection)
    monkeypatch.setattr(socket.socket, "connect_ex", reject_connection)


@pytest.fixture
def env_file(tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_bytes(b"# local\r\nTMS_BASE_URL=https://placeholder.example\r\nTMS_API_KEY=\r\nOTHER=keep-me\r\n")
    return path


def test_run_fails_before_read_request_prompt_or_save(
    env_file: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = env_file.read_bytes()
    def forbidden(*_args: object, **_kwargs: object) -> None:
        pytest.fail("Fail-closed run must not access the file, request, prompt, or save")

    with httpx.Client(transport=httpx.MockTransport(forbidden)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", forbidden)
            patch.setattr(script, "_request_once", forbidden)
            patch.setattr(script, "_save_env", forbidden)
            result = script.run(env_file, client, forbidden)
    assert result == 1
    assert env_file.read_bytes() == original
    assert list(env_file.parent.glob(".env.*")) == []
    output = capsys.readouterr()
    assert "No tenant request was sent" in output.err
    assert "manual secure configuration" in output.err
    assert "keep-me" not in output.out + output.err


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_refusal_does_not_depend_on_platform(
    platform: str, env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = env_file.read_bytes()
    with httpx.Client(transport=httpx.MockTransport(lambda _request: pytest.fail("No request"))) as client:
        with monkeypatch.context() as patch:
            patch.setattr(script.sys, "platform", platform)
            assert script.run(env_file, client, lambda: pytest.fail("No prompt")) == 1
    assert env_file.read_bytes() == original


def test_storage_fails_closed_even_after_concurrent_edit(env_file: Path) -> None:
    original = env_file.read_bytes()
    changed = original + b"OTHER_NEW=kept\r\n"
    env_file.write_bytes(changed)
    with pytest.raises(script.SafeError, match="No file was changed"):
        script._save_env(env_file, original, "SYNTHETIC_SECRET_MARKER")
    assert env_file.read_bytes() == changed
    assert list(env_file.parent.glob(".env.*")) == []


def test_response_shape_redacts_all_names_and_values() -> None:
    response = {
        "SYNTHETIC_SECRET_AS_FIELD": {"private_name": "SYNTHETIC_SECRET_VALUE"},
        "other": [{"nested": 42}, False, None],
    }
    rendered = json.dumps(script._response_shape(response))
    for text in ("SYNTHETIC_SECRET_AS_FIELD", "SYNTHETIC_SECRET_VALUE", "private_name", "nested", "other", "42"):
        assert text not in rendered
    assert "redacted" in rendered
    assert "string" in rendered and "number" in rendered and "boolean" in rendered and "null" in rendered


def test_cancellation_before_refusal_cannot_reach_a_save_boundary(
    env_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = env_file.read_bytes()

    def cancel(*_args: object, **_kwargs: object) -> None:
        raise KeyboardInterrupt

    with httpx.Client(transport=httpx.MockTransport(lambda _request: pytest.fail("No network request"))) as client:
        with monkeypatch.context() as patch:
            patch.setattr("builtins.print", cancel)
            with pytest.raises(KeyboardInterrupt):
                script.run(env_file, client, lambda: pytest.fail("No prompt"))
    assert env_file.read_bytes() == original
    assert list(env_file.parent.glob(".env.*")) == []


def test_request_helper_builds_one_post_with_no_auth() -> None:
    requests: list[httpx.Request] = []
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"field": "SYNTHETIC_SECRET_MARKER"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        response = script._request_once(client)
    assert response == {"field": "SYNTHETIC_SECRET_MARKER"}
    assert len(requests) == 1
    assert requests[0].method == "POST" and str(requests[0].url) == script.TENANTS_URL
    assert "Authorization" not in requests[0].headers
    assert json.loads(requests[0].content) == {"name": "Dellivery NDR Rescue AI"}


@pytest.mark.parametrize("status", [302, 401, 500])
def test_http_errors_do_not_retry_or_include_body(status: int) -> None:
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, text="SYNTHETIC_PRIVATE_BODY", headers={"Location": "https://example.test"})

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        with pytest.raises(script.SafeError, match=f"HTTP {status}") as error:
            script._request_once(client)
    assert calls == 1
    assert "SYNTHETIC_PRIVATE_BODY" not in str(error.value)


@pytest.mark.parametrize("body", [b"not-json SYNTHETIC_PRIVATE_BODY", b'{"a": 1, "a": 2}', b'{"x": NaN}'])
def test_invalid_json_is_rejected_without_including_body(body: bytes) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=body))) as client:
        with pytest.raises(script.SafeError, match="not valid JSON") as error:
            script._request_once(client)
    assert "SYNTHETIC_PRIVATE_BODY" not in str(error.value)


def test_request_helper_does_not_retry_timeout() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("SYNTHETIC_SECRET_MARKER", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ReadTimeout):
            script._request_once(client)
    assert calls == 1


@pytest.mark.parametrize(
    ("body", "pointer"),
    [
        ({"field": None}, "/field"),
        ({"field": " "}, "/field"),
        ({"field": "valid"}, "/missing"),
        ({"field": "bad value"}, "/field"),
        ({"field": "valid"}, ""),
    ],
)
def test_invalid_selection_does_not_change_env(
    body: dict[str, object], pointer: str, env_file: Path
) -> None:
    original = env_file.read_bytes()
    with httpx.Client(transport=httpx.MockTransport(lambda _request: pytest.fail("No request"))) as client:
        assert script.run(env_file, client, lambda: pointer) == 1
    assert env_file.read_bytes() == original


@pytest.mark.parametrize(
    "content",
    [b"TMS_API_KEY=already-set\n", b"TMS_API_KEY=\nTMS_API_KEY=\n", b"TMS_BASE_URL=x\nTMS_BASE_URL=y\n"],
)
def test_existing_key_or_duplicate_configuration_prevents_post(content: bytes, env_file: Path) -> None:
    env_file.write_bytes(content)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = script.run(env_file, client, lambda: pytest.fail("No prompt expected"))
    assert result == 1 and calls == 0
    assert env_file.read_bytes() == content


def test_changed_env_is_not_overwritten(env_file: Path) -> None:
    changed = env_file.read_bytes() + b"OTHER_NEW=kept\r\n"

    env_file.write_bytes(changed)
    with httpx.Client(transport=httpx.MockTransport(lambda _request: pytest.fail("No request"))) as client:
        result = script.run(env_file, client, lambda: pytest.fail("No prompt"))
    assert result == 1
    assert env_file.read_bytes() == changed
    assert list(env_file.parent.glob(".env.*")) == []


def test_storage_refusal_does_not_disclose_a_key(env_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(script.SafeError) as error:
        script._save_env(env_file, b"", "SYNTHETIC_SECRET_MARKER")
    assert "SYNTHETIC_SECRET_MARKER" not in str(error.value)
    output = capsys.readouterr()
    assert "SYNTHETIC_SECRET_MARKER" not in output.out + output.err


def test_explicit_json_pointer_supports_escaped_fields() -> None:
    response = {"outer/name": {"tilde~key": "SYNTHETIC_TOKEN"}}
    assert script._value_at_pointer(response, "/outer~1name/tilde~0key") == "SYNTHETIC_TOKEN"
    assert script._value_at_pointer("SYNTHETIC_TOKEN", "$") == "SYNTHETIC_TOKEN"


def test_missing_env_fields_are_added_without_changing_other_variables() -> None:
    original = b"\xef\xbb\xbf# comment\nOTHER=keep-this"
    result = script._updated_env(original, "SYNTHETIC_TOKEN")
    assert result == (
        original
        + b"\nTMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net\nTMS_API_KEY=SYNTHETIC_TOKEN\n"
    )


def test_request_helper_rejects_too_large_response() -> None:
    body = b"SYNTHETIC_PRIVATE_BODY" + b"x" * script.MAX_RESPONSE_BYTES
    with httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=body))) as client:
        with pytest.raises(script.SafeError, match="size limit") as error:
            script._request_once(client)
    assert "SYNTHETIC_PRIVATE_BODY" not in str(error.value)
