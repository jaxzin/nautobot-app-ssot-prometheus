"""Eligible host facts from read-only, exactly bound Prometheus observations."""

import re
import unicodedata
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from nautobot_ssot_prometheus.transport import PrometheusClient, PrometheusError

from .bindings import Binding, BindingError, select_target
from .projection import Held, _finite, _healthy, _Invalid, _samples

_METRICS = (
    "up",
    "node_scrape_collector_success",
    "node_os_info",
    "node_uname_info",
    "node_memory_MemTotal_bytes",
    "node_cpu_seconds_total",
)


@dataclass(frozen=True)
class HostFacts:
    os_id: str
    os_name: str
    os_version: str
    cpu_threads: int
    memory_usable_bytes: int
    architecture: str
    kernel_release: str


@dataclass(frozen=True)
class CollectedHost:
    binding: Binding
    facts: HostFacts | None
    held: tuple[Held, ...]


def _held(binding, reason):
    return CollectedHost(binding, None, (Held(reason),))


def _text(labels, name):
    value = labels.get(name)
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > 255
        or any(unicodedata.category(char).startswith("C") for char in value)
    ):
        raise _Invalid
    return value


def _single(rows, *, info=False):
    if len(rows) != 1:
        raise _Invalid
    labels, value = rows[0]
    number = _finite(value)
    if info and number != 1:
        raise _Invalid
    return labels, number


def _facts(results, target, at):
    held = []
    samples = {name: _samples(results, name, target, at, held)[0] for name in _METRICS}
    if held:
        # Shared network helpers can attach source-controlled device labels.
        # Host holds expose only static reason codes, never labels or errors.
        return None, tuple(Held(item.reason) for item in held)
    if not _healthy(samples["up"]) or not all(
        _healthy(samples["node_scrape_collector_success"], collector)
        for collector in ("cpu", "meminfo", "os", "uname")
    ):
        return None, (Held("host-collection-failed"),)

    try:
        os_labels, _ = _single(samples["node_os_info"], info=True)
        os_id = _text(os_labels, "id")
        os_name = _text(os_labels, "name")
        # Use the native OS release identity, not pretty_name or kernel version.
        os_version = _text(os_labels, "version_id")
    except _Invalid:
        held.append(Held("invalid-node_os_info"))
    try:
        uname_labels, _ = _single(samples["node_uname_info"], info=True)
        architecture = _text(uname_labels, "machine")
        kernel_release = _text(uname_labels, "release")
    except _Invalid:
        held.append(Held("invalid-node_uname_info"))
    try:
        _, memory = _single(samples["node_memory_MemTotal_bytes"])
        if memory <= 0 or not memory.is_integer():
            raise _Invalid
    except _Invalid:
        held.append(Held("invalid-node_memory_MemTotal_bytes"))
    try:
        cpus = set()
        for labels, value in samples["node_cpu_seconds_total"]:
            cpu = labels.get("cpu", "")
            if (
                not re.fullmatch(r"(?:0|[1-9][0-9]*)", cpu)
                or labels.get("mode") != "idle"
                or cpu in cpus
                or _finite(value) < 0
            ):
                raise _Invalid
            cpus.add(cpu)
        if not cpus:
            raise _Invalid
    except _Invalid:
        held.append(Held("invalid-node_cpu_seconds_total"))
    if held:
        return None, tuple(held)
    return HostFacts(
        os_id, os_name, os_version, len(cpus), int(memory), architecture, kernel_release
    ), ()


def collect_hosts(
    client: PrometheusClient, bindings: Sequence[Binding], at: float
) -> tuple[CollectedHost, ...]:
    """Collect all facts or hold the host, allowing independent hosts to continue.

    Bindings must be validated with Binding.from_dict. No source or inventory
    writes occur here. A held host has facts=None so callers retain last-good
    inventory; this pure collector neither stores nor clears previous facts.
    """
    bindings = tuple(bindings)
    if not bindings:
        return ()
    try:
        if not isinstance(at, (int, float)) or _finite(at) < 0:
            raise _Invalid
    except _Invalid:
        return tuple(_held(binding, "invalid-evaluation-time") for binding in bindings)
    if len({binding.integration_id for binding in bindings}) != 1:
        return tuple(
            _held(binding, "mixed-integration-bindings") for binding in bindings
        )
    try:
        targets = client.targets()
    except PrometheusError:
        return tuple(_held(binding, "targets-query-failed") for binding in bindings)
    resolved = []
    for binding in bindings:
        try:
            resolved.append(select_target(binding, targets))
        except BindingError:
            resolved.append(None)
    devices = Counter(binding.device_id for binding in bindings)
    target_counts = Counter(
        tuple(sorted(target.labels.items()))
        for target in resolved
        if target is not None
    )
    outcomes = []
    for binding, target in zip(bindings, resolved):
        if devices[binding.device_id] != 1:
            outcomes.append(_held(binding, "duplicate-device-binding"))
            continue
        if target is None:
            outcomes.append(_held(binding, "target-resolution-failed"))
            continue
        if target_counts[tuple(sorted(target.labels.items()))] != 1:
            outcomes.append(_held(binding, "target-bound-to-multiple-devices"))
            continue
        results, failures = {}, []
        for metric in _METRICS:
            expression = binding.selector(metric)
            if metric == "node_cpu_seconds_total":
                expression = expression[:-1] + ',mode="idle"}'
            try:
                value = client.query(expression, at)
                timestamps = client.query(f"timestamp({expression})", at)
            except PrometheusError:
                failures.append(Held(f"query-failed-{metric}"))
                continue
            results[metric] = value
            results[f"{metric}:timestamp"] = timestamps
        if failures:
            outcomes.append(CollectedHost(binding, None, tuple(failures)))
            continue
        facts, held = _facts(results, target, at)
        outcomes.append(CollectedHost(binding, facts, held))
    return tuple(outcomes)
