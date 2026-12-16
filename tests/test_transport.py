"""Transport contracts exercised without contacting a server."""

import io
import json
import traceback
from dataclasses import FrozenInstanceError

import pytest
import requests
from requests.adapters import BaseAdapter

from nautobot_ssot_prometheus.transport import (
    Connection,
    PrometheusClient,
    PrometheusError,
)


class Response:
    def __init__(self, payload=None, status=200, error=None):
        self.payload = payload
        self.status_code = status
        self.error = error
        self.closed = False

    def json(self):
        if self.error:
            raise self.error
        return self.payload

    def close(self):
        self.closed = True


class Session:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []
        self.trust_env = True
        self.closed = False

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if self.error:
            raise self.error
        return self.response

    def close(self):
        self.closed = True


def query_response(data=None, **extra):
    return Response(
        {
            "status": "success",
            "data": data
            if data is not None
            else {"resultType": "vector", "result": []},
            **extra,
        }
    )


def test_query_preserves_prefix_and_evaluation_time():
    session = Session(query_response())
    with PrometheusClient(
        Connection("http://prometheus:9090/prom"), session=session
    ) as client:
        assert client.query("up", 1000) == {"resultType": "vector", "result": []}
    assert session.calls[0][0] == "http://prometheus:9090/prom/api/v1/query"
    assert session.calls[0][1]["params"] == {"query": "up", "time": 1000}
    assert session.calls[0][1]["headers"]["Accept"] == "application/json"
    assert session.calls[0][1]["allow_redirects"] is False
    assert session.calls[0][1]["timeout"] == 30
    assert session.trust_env is False
    assert session.closed and session.response.closed


@pytest.mark.parametrize(
    "url",
    [
        "",
        "prometheus:9090",
        "//example.com",
        "ftp://example.com",
        "http:///missing",
        "https://user:password@example.com",
        "https://user@example.com",
        "https://@example.com",
        "https://example.com?x=1",
        "https://example.com?",
        "https://example.com#x",
        "https://example.com#",
        "https://{{ endpoint }}",
        "https://example.com/${path}",
        "https://example.com/%7Bendpoint%7D",
        "https://example.com/ space",
        "https://example.com/\npath",
        "https://example.com\\@other.example",
        "https://example.com:bad",
        "https://example.com:99999",
        "https://[broken",
        None,
    ],
)
def test_invalid_url_is_rejected_without_echoing_input(url):
    with pytest.raises(PrometheusError) as caught:
        Connection(url)
    assert str(caught.value) == "invalid_url"


@pytest.mark.parametrize(
    "timeout",
    [0, -1, float("nan"), float("inf"), -float("inf"), "30", None, True, [], 10**1000],
)
def test_timeout_must_be_a_finite_positive_number(timeout):
    with pytest.raises(PrometheusError, match="^invalid_timeout$"):
        Connection("https://example.com", timeout=timeout)


@pytest.mark.parametrize(
    "settings",
    [
        {"auth_type": "other"},
        {"auth_type": None},
        {"username": "unused"},
        {"password": "unused"},
        {"token": "unused"},
        {"token": ""},
        {"auth_type": "basic"},
        {"auth_type": "basic", "username": "name"},
        {"auth_type": "basic", "username": "", "password": "test-password"},
        {"auth_type": "basic", "username": "name", "password": ""},
        {
            "auth_type": "basic",
            "username": "name",
            "password": "test-password",
            "token": "unused",
        },
        {"auth_type": "basic", "username": "name:other", "password": "test-password"},
        {"auth_type": "basic", "username": "name", "password": "\u2603"},
        {"auth_type": "bearer"},
        {"auth_type": "bearer", "token": ""},
        {"auth_type": "bearer", "token": "test-token", "username": "unused"},
        {"auth_type": "bearer", "token": "test-token", "password": "unused"},
        {"auth_type": "bearer", "token": "test-token\r\nInjected: yes"},
        {"auth_type": "bearer", "token": "\u2603"},
        {"auth_type": "bearer", "token": 42},
    ],
)
def test_auth_configuration_fails_closed(settings):
    with pytest.raises(PrometheusError, match="^invalid_auth$"):
        Connection("https://example.com", **settings)


@pytest.mark.parametrize(
    "settings",
    [
        {"auth_type": "basic", "username": "name", "password": "test-password"},
        {"auth_type": "bearer", "token": "test-token"},
    ],
)
def test_credentials_are_forbidden_over_http(settings):
    with pytest.raises(PrometheusError, match="^insecure_auth$"):
        Connection("http://example.com", **settings)


@pytest.mark.parametrize("verify", [False, None, 1, "true"])
def test_https_requires_boolean_verification(verify):
    with pytest.raises(PrometheusError, match="^invalid_tls$"):
        Connection("https://example.com", verify_ssl=verify)


def test_ca_file_must_be_readable_and_applicable(tmp_path):
    with pytest.raises(PrometheusError, match="^invalid_ca$"):
        Connection("https://example.com", ca_file_path=str(tmp_path / "missing.pem"))
    with pytest.raises(PrometheusError, match="^invalid_ca$"):
        Connection("https://example.com", ca_file_path=str(tmp_path))
    ca = tmp_path / "ca.pem"
    ca.write_text("test-only CA placeholder")
    with pytest.raises(PrometheusError, match="^invalid_tls$"):
        Connection("http://example.com", ca_file_path=str(ca))
    ca.chmod(0)
    try:
        with pytest.raises(PrometheusError, match="^invalid_ca$"):
            Connection("https://example.com", ca_file_path=str(ca))
    finally:
        ca.chmod(0o600)


class CaptureAdapter(BaseAdapter):
    def __init__(self):
        self.sent = []
        self.closed = False

    def send(self, request, **kwargs):
        self.sent.append((request, kwargs))
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(
            {"status": "success", "data": {"resultType": "vector", "result": []}}
        ).encode()
        response.request = request
        return response

    def close(self):
        self.closed = True


class RedirectAdapter(CaptureAdapter):
    def __init__(self, location):
        super().__init__()
        self.location = location

    def send(self, request, **kwargs):
        response = super().send(request, **kwargs)
        response.status_code = 302
        response.headers["Location"] = self.location
        response.raw = io.BytesIO(response._content)
        response._content = False
        self.response = response
        return response


@pytest.mark.parametrize(
    "location",
    [
        "https://example.com:review-secret-marker/",
        "https://[review-secret-marker/",
        "https://[review-secret-marker]/",
        "https://example.com:999999/review-secret-marker",
        "https://example.com\uff1areview-secret-marker/",
        "https://example.com/\xffreview-secret-marker",
        "https://other.example/review-secret-marker",
    ],
)
@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"auth_type": "bearer", "token": "synthetic-token"},
        {
            "auth_type": "basic",
            "username": "synthetic-user",
            "password": "synthetic-password",
        },
    ],
)
def test_real_redirects_are_rejected_before_location_parsing(location, settings):
    session = requests.Session()
    adapter = RedirectAdapter(location)
    session.mount("https://", adapter)
    with (
        PrometheusClient(
            Connection("https://example.com/prom", **settings), session
        ) as client,
        pytest.raises(PrometheusError, match="^redirect$") as caught,
    ):
        client.query("up", 1000)
    assert len(adapter.sent) == 1
    assert (
        adapter.sent[0][0].url
        == "https://example.com/prom/api/v1/query?query=up&time=1000"
    )
    assert adapter.response.raw.closed
    assert adapter.response._content is False
    assert adapter.closed
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "review-secret-marker" not in repr(caught.value)
    assert "review-secret-marker" not in "".join(
        traceback.format_exception(caught.value)
    )


@pytest.mark.parametrize(
    "prefix",
    [
        "/prom/../other",
        "/prom/./other",
        "/prom/..",
        "/prom/.",
        "/prom/%2e%2e/other",
        "/prom/%2E/other",
        "/prom/.%2e/other",
        "/prom/%2e./other",
        "/prom/%252e%252e/other",
        "/prom/%2f../other",
        "/prom%2fchild",
        "/prom/%5c../other",
        "/prom//other",
        "/prom/%00other",
        "/prom/%0aother",
        "/prom/%GG",
        "/prom/%",
        "/prom/%ff",
        "/prom/\ud800",
        "/%70rom",
        "/prom/%7euser",
    ],
)
def test_ambiguous_prefixes_are_rejected_before_adapter_send(prefix):
    session = requests.Session()
    adapter = CaptureAdapter()
    session.mount("https://", adapter)
    try:
        with (
            pytest.raises(PrometheusError, match="^invalid_url$") as caught,
            PrometheusClient(
                Connection(f"https://example.com{prefix}"), session
            ) as client,
        ):
            client.query("up", 1000)
        assert caught.value.__context__ is None
        assert not adapter.sent
    finally:
        session.close()


@pytest.mark.parametrize(
    "prefix", ["/prom", "/prom/v1", "/a.b/.../v1", "/prefix%20name", "/~user"]
)
def test_accepted_prefix_matches_real_prepared_request(prefix):
    session = requests.Session()
    adapter = CaptureAdapter()
    session.mount("https://", adapter)
    with PrometheusClient(
        Connection(f"https://example.com{prefix}"), session
    ) as client:
        assert client.query("up", 1000)["result"] == []
    assert (
        adapter.sent[0][0].url
        == f"https://example.com{prefix}/api/v1/query?query=up&time=1000"
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com:review-secret-marker/",
        "https://[review-secret-marker/",
        "https://[review-secret-marker]/",
        "https://example.com\uff1areview-secret-marker/",
        "https://review-secret-marker..example.com/",
        "https://example.com:/review-secret-marker",
    ],
)
def test_malformed_connection_parse_errors_never_expose_input(url):
    with pytest.raises(PrometheusError, match="^invalid_url$") as caught:
        Connection(url)
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "review-secret-marker" not in "".join(
        traceback.format_exception(caught.value)
    )


@pytest.mark.parametrize(
    ("settings", "authorization"),
    [
        ({}, None),
        (
            {
                "auth_type": "basic",
                "username": "test-user",
                "password": "test-password",
            },
            "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ=",
        ),
        ({"auth_type": "bearer", "token": "test-token"}, "Bearer test-token"),
    ],
)
def test_real_requests_preparation_ignores_ambient_credentials(
    monkeypatch, tmp_path, settings, authorization
):
    netrc = tmp_path / "netrc"
    netrc.write_text(
        "machine example.com login ambient-user password ambient-password\n"
    )
    ca = tmp_path / "ca.pem"
    ca.write_text("test-only CA placeholder")
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv(
        "HTTPS_PROXY", "http://ambient-user:ambient-password@proxy.example:8080"
    )
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/nonexistent/ambient-ca.pem")
    session = requests.Session()
    adapter = CaptureAdapter()
    session.mount("https://", adapter)
    monkeypatch.setattr(requests, "Session", lambda: session)
    with PrometheusClient(
        Connection("https://example.com/prom/", ca_file_path=str(ca), **settings)
    ) as client:
        assert client.query("up", 1000)["result"] == []
    request, options = adapter.sent[0]
    assert request.url == "https://example.com/prom/api/v1/query?query=up&time=1000"
    assert request.headers.get("Authorization") == authorization
    assert request.headers["Accept"] == "application/json"
    assert not options["proxies"]
    assert options["verify"] == str(ca)
    assert adapter.closed


def test_connection_is_immutable_and_credentials_are_hidden():
    connection = Connection(
        "https://example.com",
        auth_type="basic",
        username="test-user",
        password="test-password",
    )
    assert "test-user" not in repr(connection)
    assert "test-password" not in repr(connection)
    assert "test-token" not in repr(
        Connection("https://example.com", auth_type="bearer", token="test-token")
    )
    with pytest.raises(FrozenInstanceError):
        connection.url = "http://example.com"


@pytest.mark.parametrize(
    "data",
    [
        {
            "resultType": "vector",
            "result": [{"metric": {"job": "node"}, "value": [1000, "1"]}],
        },
        {
            "resultType": "matrix",
            "result": [{"metric": {}, "values": [[900, "0"], [1000, "1"]]}],
        },
        {"resultType": "matrix", "result": []},
        {"resultType": "vector", "result": [{"metric": {}, "value": [1000, "NaN"]}]},
    ],
)
def test_query_accepts_standard_vector_and_matrix_shapes(data):
    with PrometheusClient(
        Connection("https://example.com"), Session(query_response(data))
    ) as client:
        assert client.query("up", 1000) == data


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"resultType": "scalar", "result": [1000, "1"]},
        {"resultType": "string", "result": [1000, "text"]},
        {"resultType": "vector", "result": {}},
        {"resultType": "vector", "result": [None]},
        {"resultType": "vector", "result": [{"value": [1000, "1"]}]},
        {
            "resultType": "vector",
            "result": [{"metric": {"job": 1}, "value": [1000, "1"]}],
        },
        {"resultType": "vector", "result": [{"metric": {}, "value": [1000]}]},
        {"resultType": "vector", "result": [{"metric": {}, "value": [True, "1"]}]},
        {
            "resultType": "vector",
            "result": [{"metric": {}, "value": [float("nan"), "1"]}],
        },
        {"resultType": "vector", "result": [{"metric": {}, "value": [1000, 1]}]},
        {
            "resultType": "vector",
            "result": [{"metric": {}, "value": [1000, "not-a-number"]}],
        },
        {"resultType": "matrix", "result": [{"metric": {}, "values": None}]},
        {
            "resultType": "matrix",
            "result": [{"metric": {}, "values": [[1000, "1", "extra"]]}],
        },
        {"resultType": "vector", "result": [{"metric": {}, "histogram": [1000, {}]}]},
        {
            "resultType": "matrix",
            "result": [{"metric": {}, "values": [], "histograms": [[1000, {}]]}],
        },
    ],
)
def test_query_rejects_malformed_or_unsupported_results(data):
    response = query_response(data)
    with (
        PrometheusClient(
            Connection("https://example.com"), Session(response)
        ) as client,
        pytest.raises(PrometheusError, match="^invalid_result$"),
    ):
        client.query("up", 1000)
    assert response.closed


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        (None, "invalid_response"),
        ([], "invalid_response"),
        ({}, "invalid_response"),
        ({"status": "error", "error": "sensitive-body"}, "api_error"),
        ({"status": "other", "data": {}}, "invalid_response"),
        ({"status": "success"}, "invalid_response"),
        ({"status": "success", "data": None}, "invalid_response"),
        ({"status": "success", "data": []}, "invalid_response"),
        (
            {"status": "success", "data": {}, "warnings": ["sensitive-body"]},
            "query_warnings",
        ),
        (
            {"status": "success", "data": {}, "warnings": "sensitive-body"},
            "invalid_response",
        ),
        ({"status": "success", "data": {}, "warnings": None}, "invalid_response"),
    ],
)
def test_envelope_errors_use_only_safe_codes(payload, code):
    with (
        PrometheusClient(
            Connection("https://example.com"), Session(Response(payload))
        ) as client,
        pytest.raises(PrometheusError) as caught,
    ):
        client.query("up", 1000)
    assert str(caught.value) == code
    assert caught.value.code == code
    assert "sensitive-body" not in repr(caught.value)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (301, "redirect"),
        (302, "redirect"),
        (307, "redirect"),
        (308, "redirect"),
        (204, "http_error"),
        (401, "http_error"),
        (500, "http_error"),
    ],
)
def test_redirect_and_http_errors_do_not_decode_bodies(status, code):
    response = Response(status=status, error=AssertionError("body must not be read"))
    session = Session(response)
    with (
        PrometheusClient(Connection("https://example.com"), session) as client,
        pytest.raises(PrometheusError, match=f"^{code}$"),
    ):
        client.query("up", 1000)
    assert len(session.calls) == 1
    assert response.closed


@pytest.mark.parametrize(
    "error",
    [
        requests.Timeout("sensitive-body"),
        requests.ConnectionError("sensitive-body"),
        requests.exceptions.InvalidHeader("sensitive-body"),
        OSError("sensitive-body"),
        ValueError("sensitive-body"),
    ],
)
def test_request_errors_do_not_retain_sensitive_exception_context(error):
    with (
        PrometheusClient(
            Connection("https://example.com"), Session(error=error)
        ) as client,
        pytest.raises(PrometheusError, match="^request_failed$") as caught,
    ):
        client.query("up", 1000)
    assert caught.value.__context__ is None
    assert "sensitive-body" not in "".join(traceback.format_exception(caught.value))


def test_json_errors_are_safe_and_response_is_closed():
    response = Response(error=ValueError("sensitive-body"))
    with (
        PrometheusClient(
            Connection("https://example.com"), Session(response)
        ) as client,
        pytest.raises(PrometheusError, match="^invalid_json$") as caught,
    ):
        client.query("up", 1000)
    assert caught.value.__context__ is None
    assert response.closed


def test_targets_returns_only_active_targets():
    response = Response(
        {
            "status": "success",
            "data": {
                "activeTargets": [{"labels": {"job": "node"}}],
                "droppedTargets": [{}],
            },
        }
    )
    session = Session(response)
    with PrometheusClient(Connection("https://example.com/prom"), session) as client:
        assert client.targets() == [{"labels": {"job": "node"}}]
    assert session.calls[0][0] == "https://example.com/prom/api/v1/targets"


@pytest.mark.parametrize(
    "data", [{}, {"activeTargets": None}, {"activeTargets": {}}, {"activeTargets": [1]}]
)
def test_targets_rejects_bad_shape(data):
    with (
        PrometheusClient(
            Connection("https://example.com"),
            Session(Response({"status": "success", "data": data})),
        ) as client,
        pytest.raises(PrometheusError, match="^invalid_result$"),
    ):
        client.targets()


@pytest.mark.parametrize(
    ("expression", "at"),
    [("", 1000), (None, 1000), ("up", float("nan")), ("up", "1000"), ("up", True)],
)
def test_invalid_query_is_rejected_before_io(expression, at):
    session = Session()
    with (
        PrometheusClient(Connection("https://example.com"), session) as client,
        pytest.raises(PrometheusError, match="^invalid_query$"),
    ):
        client.query(expression, at)
    assert not session.calls


def test_close_is_idempotent_and_prevents_session_reuse():
    session = Session(query_response())
    client = PrometheusClient(Connection("https://example.com"), session)
    client.close()
    client.close()
    with pytest.raises(PrometheusError, match="^client_closed$"):
        client.targets()
    assert session.closed
    assert not session.calls


@pytest.mark.parametrize("resource", ["session", "response"])
def test_cleanup_errors_do_not_expose_underlying_exception(monkeypatch, resource):
    response = query_response()
    session = Session(response)
    client = PrometheusClient(Connection("https://example.com"), session)

    def fail_close():
        raise requests.ConnectionError("sensitive-body")

    monkeypatch.setattr(
        session if resource == "session" else response, "close", fail_close
    )
    with pytest.raises(PrometheusError, match="^request_failed$") as caught:
        if resource == "session":
            client.close()
        else:
            client.query("up", 1000)
    assert caught.value.__context__ is None
    assert "sensitive-body" not in "".join(traceback.format_exception(caught.value))


def test_targets_warnings_also_hold_results():
    response = Response(
        {
            "status": "success",
            "data": {"activeTargets": []},
            "warnings": ["sensitive-body"],
        }
    )
    with (
        PrometheusClient(
            Connection("https://example.com"), Session(response)
        ) as client,
        pytest.raises(PrometheusError, match="^query_warnings$"),
    ):
        client.targets()
