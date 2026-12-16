"""Collect a source projection using standard Prometheus query and target APIs."""

import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace

from nautobot_ssot_prometheus.transport import PrometheusClient, PrometheusError

from .bindings import Binding, BindingError, Target, select_target
from .projection import Held, Projection, project

METRICS = (
    "up",
    "node_scrape_collector_success",
    "node_network_info",
    "node_network_mtu_bytes",
    "node_network_protocol_type",
    "node_network_address_info",
)


@dataclass(frozen=True)
class CollectedBinding:
    binding: Binding
    target: Target | None
    projection: Projection


def _held(binding, reason, target=None):
    return CollectedBinding(
        binding, target, Projection((), (), (Held(reason),), False, False)
    )


def collect(
    client: PrometheusClient, bindings: Sequence[Binding], at: float
) -> tuple[CollectedBinding, ...]:
    """Continue independent targets/fields while retaining every required failure.

    Bindings must have been validated with Binding.from_dict. This function
    neither follows target URLs nor creates inventory or observation records.
    """
    bindings = tuple(bindings)
    if not bindings:
        return ()
    if (
        isinstance(at, bool)
        or not isinstance(at, (int, float))
        or not math.isfinite(at)
        or at < 0
    ):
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
            outcomes.append(_held(binding, "duplicate-device-binding", target))
            continue
        if target is None:
            outcomes.append(_held(binding, "target-resolution-failed"))
            continue
        if target_counts[tuple(sorted(target.labels.items()))] != 1:
            outcomes.append(_held(binding, "target-bound-to-multiple-devices", target))
            continue
        results, failures = {}, []
        for metric in METRICS:
            expression = binding.selector(metric)
            try:
                value = client.query(expression, at)
                timestamps = client.query(f"timestamp({expression})", at)
            except PrometheusError:
                failures.append(Held(f"query-failed-{metric}"))
                continue
            results[metric] = value
            results[f"{metric}:timestamp"] = timestamps
        projection = project(binding, target, results, at)
        if failures:
            projection = replace(projection, held=(*projection.held, *failures))
        outcomes.append(CollectedBinding(binding, target, projection))
    return tuple(outcomes)
