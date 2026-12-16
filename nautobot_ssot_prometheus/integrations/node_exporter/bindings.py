"""Exact, operator-verified Device-to-target bindings."""

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from hashlib import sha256
from ipaddress import ip_address, ip_network
from types import MappingProxyType
from uuid import UUID

DATASET_REVISION = "node-exporter-inventory-v1"
ADDRESS_POLICY = "exclude-ipv4-ipv6-loopback-and-link-local-v1"
_LABEL = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*\Z")
_METRIC = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*\Z")
_DURATION = re.compile(
    r"(?:(\d+)y)?(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?(?:(\d+)ms)?\Z"
)


def _address_in_scope(address):
    """Apply the shared address policy to a parsed IPv4/IPv6 address."""
    return not (address.is_loopback or address.is_link_local)


class BindingError(ValueError):
    """A safe reason code, never a source label or a configuration value."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, order=True)
class _AddressScope:
    namespace_id: str
    interface_include: tuple[str, ...]
    prefixes: tuple[str, ...]

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) != {
            "namespace_id",
            "interface_include",
            "prefixes",
        }:
            raise ValueError
        for key in ("interface_include", "prefixes"):
            if (
                not isinstance(value[key], list)
                or not value[key]
                or any(not isinstance(item, str) or not item for item in value[key])
            ):
                raise ValueError
        for prefix in value["prefixes"]:
            if "%" in prefix or str(ip_network(prefix)) != prefix:
                raise ValueError
        return cls(
            str(UUID(value["namespace_id"])),
            tuple(sorted(set(value["interface_include"]))),
            tuple(sorted(set(value["prefixes"]))),
        )


@dataclass(frozen=True)
class Binding:
    device_id: str
    integration_id: str
    namespace_id: str
    target_labels: Mapping[str, str]
    interface_include: tuple[str, ...]
    interface_exclude: tuple[str, ...]
    address_scopes: tuple[_AddressScope, ...] | None = None

    @classmethod
    def from_dict(cls, device_id: str, value: dict) -> "Binding":
        keys = {
            "integration_id",
            "namespace_id",
            "target_labels",
            "interface_include",
            "interface_exclude",
        }
        try:
            if not isinstance(value, dict) or set(value) not in (
                keys,
                keys | {"address_scopes"},
            ):
                raise ValueError
            ids = tuple(
                str(UUID(item))
                for item in (device_id, value["integration_id"], value["namespace_id"])
            )
            labels = value["target_labels"]
            if not isinstance(labels, dict) or not labels:
                raise ValueError
            if any(
                not isinstance(k, str)
                or not _LABEL.fullmatch(k)
                or k.startswith("__")
                or not isinstance(v, str)
                or not v
                for k, v in labels.items()
            ):
                raise ValueError
            patterns = []
            for key in ("interface_include", "interface_exclude"):
                items = value[key]
                if not isinstance(items, list) or any(
                    not isinstance(item, str) or not item for item in items
                ):
                    raise ValueError
                patterns.append(tuple(items))
            scopes = None
            if "address_scopes" in value:
                if not isinstance(value["address_scopes"], list):
                    raise ValueError
                scopes = tuple(
                    sorted(
                        {_AddressScope.parse(item) for item in value["address_scopes"]}
                    )
                )
            return cls(*ids, MappingProxyType(dict(labels)), *patterns, scopes)
        except (ValueError, TypeError, AttributeError):
            raise BindingError("invalid-binding") from None

    def _namespace_for(self, interface: str, host: str) -> str:
        """Resolve routing only; top-level interface/address admission is separate."""
        if self.address_scopes is None:
            return self.namespace_id
        address = ip_address(host)
        matches = {
            rule.namespace_id
            for rule in self.address_scopes
            if any(
                fnmatchcase(interface, pattern) for pattern in rule.interface_include
            )
            and any(address in ip_network(prefix) for prefix in rule.prefixes)
        }
        if not matches:
            raise BindingError("unmatched-address-scope")
        if len(matches) != 1:
            raise BindingError("ambiguous-address-scope")
        return matches.pop()

    def select(self, interface: str) -> str:
        if any(fnmatchcase(interface, pattern) for pattern in self.interface_exclude):
            return "excluded"
        if any(fnmatchcase(interface, pattern) for pattern in self.interface_include):
            return "included"
        return "unmatched"

    def selector(self, metric: str) -> str:
        if not isinstance(metric, str) or not _METRIC.fullmatch(metric):
            raise BindingError("invalid-metric-name")
        labels = ",".join(
            f"{key}={json.dumps(value, ensure_ascii=False)}"
            for key, value in sorted(self.target_labels.items())
        )
        return f"{metric}{{{labels}}}"

    def scope_revision(self) -> str:
        value = {
            "device_id": self.device_id,
            "integration_id": self.integration_id,
            "namespace_id": self.namespace_id,
            "target_labels": dict(self.target_labels),
            "interface_include": self.interface_include,
            "interface_exclude": self.interface_exclude,
            "dataset_revision": DATASET_REVISION,
            "address_policy": ADDRESS_POLICY,
        }
        if self.address_scopes is not None:
            value["address_scopes"] = [
                (rule.namespace_id, rule.interface_include, rule.prefixes)
                for rule in self.address_scopes
            ]
        return sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()


@dataclass(frozen=True)
class Target:
    labels: Mapping[str, str]
    scrape_interval: float


def select_target(binding: Binding, targets: list[dict]) -> Target:
    """Resolve against the API's activeTargets list, not discoveredLabels or URL."""
    matches = []
    for target in targets:
        if not isinstance(target, dict) or not isinstance(target.get("labels"), dict):
            raise BindingError("invalid-target")
        labels = target["labels"]
        if all(
            labels.get(key) == value for key, value in binding.target_labels.items()
        ):
            matches.append(target)
    if len(matches) != 1:
        raise BindingError("target-count")
    labels = matches[0]["labels"]
    if any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in labels.items()
    ):
        raise BindingError("invalid-target")
    raw_interval = matches[0].get("scrapeInterval")
    match = _DURATION.fullmatch(raw_interval) if isinstance(raw_interval, str) else None
    if not match or not any(match.groups()):
        raise BindingError("invalid-scrape-interval")
    interval = sum(
        int(part or 0) * scale
        for part, scale in zip(
            match.groups(), (31536000, 604800, 86400, 3600, 60, 1, 0.001)
        )
    )
    if interval <= 0:
        raise BindingError("invalid-scrape-interval")
    return Target(MappingProxyType(dict(labels)), interval)
