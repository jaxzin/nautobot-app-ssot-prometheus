"""Native settings/provider boundary tests using the real transport connection."""

import traceback
from dataclasses import dataclass, field

import pytest

from nautobot_ssot_prometheus.native.connection import connection_from_integration
from nautobot_ssot_prometheus.transport import Connection, PrometheusError


@dataclass
class IntegrationSettings:
    remote_url: str = "http://prometheus:9090"
    extra_config: object = field(default_factory=lambda: {"auth_type": "none"})
    http_method: str = ""
    headers: object = None
    timeout: float = 30
    verify_ssl: bool = True
    ca_file_path: str = ""
    secrets_group: object = None

    def render_remote_url(self, context):
        pytest.fail("Native URL rendering is forbidden")

    def render_headers(self, context):
        pytest.fail("Native header rendering is forbidden")

    def render_extra_config(self, context):
        pytest.fail("Native extra_config rendering is forbidden")


class SecretProvider:
    """Only the native provider boundary is doubled; arguments remain strict."""

    def __init__(self, values=None, failure_type=None, error=None):
        self.values = (
            values
            if values is not None
            else {
                "token": "synthetic-token",
                "username": "synthetic-user",
                "password": "synthetic-password",
            }
        )
        self.failure_type = failure_type
        self.error = error
        self.calls = []

    def get_secret_value(self, *, access_type, secret_type, obj):
        self.calls.append((access_type, secret_type, obj))
        if secret_type == self.failure_type:
            raise self.error
        return self.values[secret_type]


@pytest.mark.parametrize("http_method", ["", "GET"])
@pytest.mark.parametrize("headers", [None, {}])
def test_none_maps_explicit_native_settings(http_method, headers):
    integration = IntegrationSettings(http_method=http_method, headers=headers)
    result = connection_from_integration(integration)
    assert isinstance(result, Connection)
    assert result.url == "http://prometheus:9090"
    assert result.auth_type == "none"
    assert result.timeout == 30
    assert result.verify_ssl is True
    assert result.ca_file_path is None
    assert (result.username, result.password, result.token) == (None, None, None)


def test_native_https_settings_preserve_prefix_and_ca(tmp_path):
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("synthetic CA fixture")
    integration = IntegrationSettings(
        remote_url="https://prometheus:9090/prefix/",
        timeout=7,
        ca_file_path=str(ca_file),
    )
    result = connection_from_integration(integration)
    assert result.url == "https://prometheus:9090/prefix/"
    assert result.timeout == 7
    assert result.verify_ssl is True
    assert result.ca_file_path == str(ca_file)


@pytest.mark.parametrize(
    ("auth_type", "secret_types", "expected"),
    [
        ("bearer", ["token"], (None, None, "synthetic-token")),
        (
            "basic",
            ["username", "password"],
            ("synthetic-user", "synthetic-password", None),
        ),
    ],
)
def test_native_auth_resolves_exact_provider_arguments(
    auth_type, secret_types, expected
):
    provider = SecretProvider()
    integration = IntegrationSettings(
        remote_url="https://prometheus:9090",
        extra_config={"auth_type": auth_type},
        secrets_group=provider,
    )
    result = connection_from_integration(integration)
    assert isinstance(result, Connection)
    assert result.auth_type == auth_type
    assert (result.username, result.password, result.token) == expected
    assert len(provider.calls) == len(secret_types)
    for call, secret_type in zip(provider.calls, secret_types, strict=True):
        assert call[:2] == ("HTTP(S)", secret_type)
        assert call[2] is integration


@pytest.mark.parametrize("auth_type", ["basic", "bearer"])
def test_authenticated_mode_requires_group(auth_type):
    integration = IntegrationSettings(
        remote_url="https://prometheus:9090", extra_config={"auth_type": auth_type}
    )
    with pytest.raises(PrometheusError, match="^invalid_auth$"):
        connection_from_integration(integration)


def test_none_rejects_unused_group_without_resolving():
    provider = SecretProvider()
    with pytest.raises(PrometheusError, match="^invalid_auth$"):
        connection_from_integration(IntegrationSettings(secrets_group=provider))
    assert provider.calls == []


@pytest.mark.parametrize(
    "extra_config",
    [
        None,
        {},
        [],
        "basic",
        {"auth_type": None},
        {"auth_type": []},
        {"auth_type": "oauth"},
        {"auth_type": "BASIC"},
        {"auth_type": "{{ mode }}"},
        {"auth_type": "bearer", "token": "synthetic-inline-token"},
        {"auth_type": "basic", "timeout": 5},
    ],
)
def test_invalid_auth_configuration_never_resolves_secrets(extra_config):
    provider = SecretProvider()
    integration = IntegrationSettings(
        remote_url="https://prometheus:9090",
        extra_config=extra_config,
        secrets_group=provider,
    )
    with pytest.raises(PrometheusError):
        connection_from_integration(integration)
    assert provider.calls == []


@pytest.mark.parametrize("auth_type", ["basic", "bearer"])
@pytest.mark.parametrize(
    "settings",
    [
        {"headers": {"Authorization": "synthetic-inline-secret"}},
        {"headers": {"Accept": "application/json"}},
        {"headers": {"X-Header": "{{ secret }}"}},
        {"http_method": "POST"},
        {"http_method": "get"},
        {"http_method": None},
        {"remote_url": "http://prometheus:9090"},
        {"remote_url": "https://user:synthetic-password@prometheus"},
        {"remote_url": "https://prometheus?token=synthetic-token"},
        {"remote_url": "https://prometheus/#fragment"},
        {"remote_url": "https://{{ endpoint }}"},
        {"remote_url": "https://prometheus/%7Bendpoint%7D"},
        {"remote_url": "https://prometheus/../secret"},
        {"remote_url": "ftp://prometheus"},
        {"remote_url": ""},
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": True},
        {"timeout": "30"},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"verify_ssl": False},
        {"verify_ssl": "true"},
        {"ca_file_path": "/nonexistent-synthetic-ca-file"},
        {"ca_file_path": False},
    ],
)
def test_unsupported_settings_fail_before_secret_access(auth_type, settings):
    provider = SecretProvider()
    native_settings = {
        "remote_url": "https://prometheus:9090",
        "extra_config": {"auth_type": auth_type},
        "secrets_group": provider,
        **settings,
    }
    with pytest.raises(PrometheusError):
        connection_from_integration(IntegrationSettings(**native_settings))
    assert provider.calls == []


@pytest.mark.parametrize(
    ("auth_type", "secret_type", "value"),
    [
        ("bearer", "token", None),
        ("bearer", "token", ""),
        ("bearer", "token", "bad token"),
        ("bearer", "token", "bad\ntoken"),
        ("basic", "username", "user:name"),
        ("basic", "password", ""),
        ("basic", "password", "bad\npassword"),
    ],
)
def test_resolved_credentials_are_validated_by_real_connection(
    auth_type, secret_type, value
):
    provider = SecretProvider()
    provider.values[secret_type] = value
    integration = IntegrationSettings(
        remote_url="https://prometheus:9090",
        extra_config={"auth_type": auth_type},
        secrets_group=provider,
    )
    with pytest.raises(PrometheusError, match="^invalid_auth$"):
        connection_from_integration(integration)


@pytest.mark.parametrize(
    ("auth_type", "secret_type"),
    [("bearer", "token"), ("basic", "username"), ("basic", "password")],
)
@pytest.mark.parametrize("error_class", [RuntimeError, KeyError, PrometheusError])
def test_provider_failures_leave_no_secret_exception_context(
    auth_type, secret_type, error_class, caplog
):
    marker = "SYNTHETIC_PROVIDER_SECRET_DO_NOT_LOG"
    provider = SecretProvider(failure_type=secret_type, error=error_class(marker))
    integration = IntegrationSettings(
        remote_url="https://prometheus:9090",
        extra_config={"auth_type": auth_type},
        secrets_group=provider,
    )
    with pytest.raises(PrometheusError) as caught:
        connection_from_integration(integration)
    assert caught.value.code == "secret_resolution_failed"
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert marker not in "".join(traceback.format_exception(caught.value))
    assert marker not in caplog.text
