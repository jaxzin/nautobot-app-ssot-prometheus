"""Map explicit native ExternalIntegration settings to the standard transport."""

from dataclasses import replace
from urllib.parse import urlsplit

from nautobot_ssot_prometheus.transport import Connection, PrometheusError


def connection_from_integration(integration) -> Connection:
    """Validate literal native settings before resolving any provider secrets."""
    config = integration.extra_config
    if (
        type(config) is not dict
        or config.keys() != {"auth_type"}
        or config["auth_type"] not in ("none", "basic", "bearer")
    ):
        raise PrometheusError("invalid_auth")
    auth_type = config["auth_type"]
    if integration.headers not in (None, {}) or integration.http_method not in (
        "",
        "GET",
    ):
        raise PrometheusError("unsupported_settings")

    # Reuse the transport's URL, timeout, TLS and CA checks before secrets exist.
    # No native render helper is safe here: these settings must remain literal.
    connection = Connection(
        url=integration.remote_url,
        timeout=integration.timeout,
        verify_ssl=integration.verify_ssl,
        ca_file_path=None
        if integration.ca_file_path == ""
        else integration.ca_file_path,
    )
    group = integration.secrets_group
    if auth_type == "none":
        if group is not None:
            raise PrometheusError("invalid_auth")
        return connection
    if group is None:
        raise PrometheusError("invalid_auth")
    if urlsplit(connection.url).scheme != "https":
        raise PrometheusError("insecure_auth")

    credentials = None
    try:
        secret_types = ("token",) if auth_type == "bearer" else ("username", "password")
        credentials = {
            secret_type: group.get_secret_value(
                access_type="HTTP(S)", secret_type=secret_type, obj=integration
            )
            for secret_type in secret_types
        }
    except Exception:  # noqa: BLE001 - all provider failures must be sanitized
        # Providers may raise arbitrary exceptions containing credentials.
        # Raise outside the handler to discard, not merely suppress, context.
        credentials = None
    if credentials is None:
        raise PrometheusError("secret_resolution_failed")
    return replace(connection, auth_type=auth_type, **credentials)
