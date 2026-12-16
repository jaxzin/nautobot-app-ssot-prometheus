"""Read-only Prometheus API transport with explicit connection and trust settings."""

import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

import requests
from requests.auth import HTTPBasicAuth


class PrometheusError(Exception):
    """A stable reason code, never a remote body or underlying exception message."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _url_scheme(url):
    if not isinstance(url, str) or not url:
        raise PrometheusError("invalid_url")
    decoded = unquote(url)
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise PrometheusError("invalid_url")
    if any(char in url for char in "?#\\") or any(char in decoded for char in "{}<>$"):
        raise PrometheusError("invalid_url")
    valid = False
    scheme = None
    try:
        parts = urlsplit(url)
        scheme = parts.scheme
        valid = (
            scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
            and "%" not in parts.netloc
            and not parts.netloc.endswith(":")
            and ".." not in parts.hostname
            and (parts.port is None or parts.port > 0)
            and _literal_path(parts.path)
        )
        if valid:
            # Exercise the same URL preparation as the HTTP client, without I/O.
            # A prefix must survive preparation byte-for-byte (except empty /).
            prepared = requests.PreparedRequest()
            prepared.prepare_url(url, None)
            valid = urlsplit(prepared.url).path == (parts.path or "/")
    except (ValueError, requests.RequestException):
        valid = False
    if not valid:
        raise PrometheusError("invalid_url")
    return scheme


def _literal_path(path):
    # Check every encoding layer so intermediaries cannot reveal dot segments or
    # separators that were invisible to the client's first decoding pass.
    while True:
        path.encode("utf-8", errors="strict")
        if (
            any(segment in (".", "..") for segment in path.split("/"))
            or "//" in path
            or any(char in path for char in "\\?#{}<>$")
            or any(ord(char) < 32 or ord(char) == 127 for char in path)
            or re.search(r"%(?![0-9a-fA-F]{2})|%(?:2[fF]|5[cC])", path)
        ):
            return False
        decoded = unquote(path, errors="strict")
        if decoded == path:
            return True
        path = decoded


def _credential(value):
    # requests encodes Basic credentials as latin-1; disallow control characters.
    return (
        isinstance(value, str)
        and bool(value)
        and all(32 <= ord(char) <= 255 and ord(char) != 127 for char in value)
    )


@dataclass(frozen=True)
class Connection:
    """Validated settings; HTTP is permitted only for unauthenticated access."""

    url: str
    auth_type: str = "none"
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    token: str | None = field(default=None, repr=False)
    timeout: float = 30
    verify_ssl: bool = True
    ca_file_path: str | None = None

    def __post_init__(self):
        scheme = _url_scheme(self.url)
        if not _finite_number(self.timeout) or self.timeout <= 0:
            raise PrometheusError("invalid_timeout")
        if type(self.verify_ssl) is not bool or (
            scheme == "https" and not self.verify_ssl
        ):
            raise PrometheusError("invalid_tls")
        if scheme == "http" and self.ca_file_path is not None:
            raise PrometheusError("invalid_tls")

        valid_auth = False
        if self.auth_type == "none":
            valid_auth = (
                self.username is None and self.password is None and self.token is None
            )
        elif self.auth_type == "basic":
            valid_auth = (
                _credential(self.username)
                and ":" not in self.username
                and _credential(self.password)
                and self.token is None
            )
        elif self.auth_type == "bearer":
            valid_auth = (
                _credential(self.token)
                and self.token.isascii()
                and not any(char.isspace() for char in self.token)
                and self.username is None
                and self.password is None
            )
        if not valid_auth:
            raise PrometheusError("invalid_auth")
        if scheme == "http" and self.auth_type != "none":
            raise PrometheusError("insecure_auth")

        if self.ca_file_path is not None:
            readable = False
            if isinstance(self.ca_file_path, str) and self.ca_file_path:
                try:
                    path = Path(self.ca_file_path)
                    if path.is_file():
                        with path.open("rb"):
                            readable = True
                except (OSError, ValueError):
                    pass
            if not readable:
                raise PrometheusError("invalid_ca")


def _sample(sample):
    if not (
        isinstance(sample, list)
        and len(sample) == 2
        and _finite_number(sample[0])
        and isinstance(sample[1], str)
    ):
        return False
    try:
        float(sample[1])
    except ValueError:
        return False
    # Prometheus permits NaN/Inf values. Source-specific eligibility is downstream.
    return True


def _query_data(data):
    kind = data.get("resultType")
    result = data.get("result")
    if kind not in ("vector", "matrix") or not isinstance(result, list):
        raise PrometheusError("invalid_result")
    for series in result:
        if not isinstance(series, dict) or not isinstance(series.get("metric"), dict):
            raise PrometheusError("invalid_result")
        if "histogram" in series or "histograms" in series:
            raise PrometheusError("invalid_result")
        if not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in series["metric"].items()
        ):
            raise PrometheusError("invalid_result")
        if kind == "vector":
            valid = _sample(series.get("value"))
        else:
            samples = series.get("values")
            valid = isinstance(samples, list) and all(
                _sample(sample) for sample in samples
            )
        if not valid:
            raise PrometheusError("invalid_result")
    return data


def _close(resource):
    failed = False
    try:
        resource.close()
    except (requests.RequestException, OSError):
        failed = True
    if failed:
        raise PrometheusError("request_failed")


def _reject_redirect(response, *args, **kwargs):
    # Session.send prepares a next request even with allow_redirects=False.
    # Response hooks run before that preparation and any Location parsing.
    if 300 <= response.status_code < 400:
        _close(response)
        raise PrometheusError("redirect")
    return response


class PrometheusClient:
    """Owns and closes its session, including an internal/test-injected session."""

    def __init__(self, connection: Connection, session=None):
        self._connection = connection
        self._session = requests.Session() if session is None else session
        self._session.trust_env = False
        self._closed = False

    def _get(self, endpoint, params=None):
        if self._closed:
            raise PrometheusError("client_closed")
        connection = self._connection
        headers = {"Accept": "application/json"}
        auth = None
        if connection.auth_type == "basic":
            auth = HTTPBasicAuth(connection.username, connection.password)
        elif connection.auth_type == "bearer":
            headers["Authorization"] = f"Bearer {connection.token}"
        response = None
        try:
            response = self._session.get(
                f"{connection.url.rstrip('/')}/api/v1/{endpoint}",
                params=params,
                headers=headers,
                auth=auth,
                timeout=connection.timeout,
                verify=connection.ca_file_path or connection.verify_ssl,
                allow_redirects=False,
                hooks={"response": _reject_redirect},
            )
        except (requests.RequestException, OSError, ValueError):
            pass
        # Raise outside the handler so secret-bearing exceptions are not retained.
        if response is None:
            raise PrometheusError("request_failed")
        try:
            if 300 <= response.status_code < 400:
                raise PrometheusError("redirect")
            if response.status_code != 200:
                raise PrometheusError("http_error")
            decoded = False
            payload = None
            try:
                payload = response.json()
                decoded = True
            except (ValueError, requests.RequestException):
                pass
            if not decoded:
                raise PrometheusError("invalid_json")
        finally:
            _close(response)
        if not isinstance(payload, dict):
            raise PrometheusError("invalid_response")
        if payload.get("status") == "error":
            raise PrometheusError("api_error")
        if payload.get("status") != "success" or not isinstance(
            payload.get("data"), dict
        ):
            raise PrometheusError("invalid_response")
        warnings = payload.get("warnings", [])
        if not isinstance(warnings, list):
            raise PrometheusError("invalid_response")
        if warnings:
            raise PrometheusError("query_warnings")
        return payload["data"]

    def query(self, expression: str, at: float) -> dict:
        """Return validated vector/matrix data at the caller's evaluation time."""
        if (
            not isinstance(expression, str)
            or not expression.strip()
            or not _finite_number(at)
        ):
            raise PrometheusError("invalid_query")
        return _query_data(self._get("query", {"query": expression, "time": at}))

    def targets(self) -> list[dict]:
        """Return active target records; binding validation belongs to the caller."""
        targets = self._get("targets").get("activeTargets")
        if not isinstance(targets, list) or not all(
            isinstance(target, dict) for target in targets
        ):
            raise PrometheusError("invalid_result")
        return targets

    def close(self):
        """Release the session; subsequent requests are rejected."""
        if not self._closed:
            self._closed = True
            _close(self._session)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
