from copy import deepcopy
from dataclasses import replace
from types import MappingProxyType

from test_projection import LABELS, data, setup

from nautobot_ssot_prometheus.integrations.node_exporter.collection import collect
from nautobot_ssot_prometheus.transport import PrometheusError


class Client:
    def __init__(self, failures=(), target_failure=False):
        self.queries = []
        self.failures = failures
        self.target_failure = target_failure
        self.target_calls = 0

    def targets(self):
        self.target_calls += 1
        if self.target_failure:
            raise PrometheusError("request_failed")
        return [
            {
                "labels": LABELS,
                "scrapeInterval": "15s",
                "scrapeUrl": "http://never-contact.invalid/metrics",
            }
        ]

    def query(self, expression, at):
        self.queries.append((expression, at))
        timestamp = expression.startswith("timestamp(")
        selector = expression[len("timestamp(") : -1] if timestamp else expression
        metric = selector.split("{", 1)[0]
        if metric in self.failures:
            raise PrometheusError("query_warning")
        key = f"{metric}:timestamp" if timestamp else metric
        return deepcopy(data()[key])


def test_collect_queries_only_prometheus_and_pairs_real_timestamps():
    client = Client()
    binding, _ = setup()
    outcomes = collect(client, [binding], at=1000)
    assert len(outcomes) == 1
    assert not outcomes[0].projection.held
    assert outcomes[0].projection.interfaces[0].name == "eth0"
    assert client.target_calls == 1
    assert len(client.queries) == 12
    assert all(at == 1000 for _, at in client.queries)
    for metric in data():
        if not metric.endswith(":timestamp"):
            assert (binding.selector(metric), 1000) in client.queries
            assert (f"timestamp({binding.selector(metric)})", 1000) in client.queries


def test_optional_query_failure_is_visible_without_blocking_independent_data():
    result = collect(Client(failures={"node_network_mtu_bytes"}), [setup()[0]], 1000)[
        0
    ].projection
    assert len(result.interfaces) == 2 and result.addresses
    assert result.interfaces[0].mtu is None
    assert any(
        item.reason == "query-failed-node_network_mtu_bytes" for item in result.held
    )


def test_failed_address_query_preserves_interfaces():
    result = collect(
        Client(failures={"node_network_address_info"}), [setup()[0]], 1000
    )[0].projection
    assert len(result.interfaces) == 2 and not result.addresses
    assert not result.addresses_complete


def test_failed_targets_lookup_holds_without_queries():
    client = Client(target_failure=True)
    result = collect(client, [setup()[0]], 1000)[0]
    assert result.target is None and result.projection.held
    assert not client.queries


def test_duplicate_bindings_cannot_claim_the_same_source_target():
    client = Client()
    binding, _ = setup()
    outcomes = collect(client, [binding, binding], 1000)
    assert len(outcomes) == 2
    assert all(
        result.projection.held and not result.projection.interfaces
        for result in outcomes
    )
    assert not client.queries


def test_invalid_time_cannot_trigger_requests():
    client = Client()
    result = collect(client, [setup()[0]], float("nan"))[0]
    assert result.projection.held
    assert not client.queries and client.target_calls == 0


def test_two_devices_cannot_select_one_target():
    binding, _ = setup()
    other = replace(binding, device_id="00000000-0000-4000-8000-000000000099")
    client = Client()
    outcomes = collect(client, [binding, other], 1000)
    assert all(
        item.projection.held[0].reason == "target-bound-to-multiple-devices"
        for item in outcomes
    )
    assert not client.queries


def test_mixed_integrations_fail_before_requesting_data():
    binding, _ = setup()
    other = replace(binding, integration_id="00000000-0000-4000-8000-000000000099")
    client = Client()
    outcomes = collect(client, [binding, other], 1000)
    assert all(
        item.projection.held[0].reason == "mixed-integration-bindings"
        for item in outcomes
    )
    assert not client.queries and client.target_calls == 0


def test_one_failed_target_does_not_block_an_independent_binding():
    class TwoTargets(Client):
        def targets(self):
            return [
                *super().targets(),
                {
                    "labels": {**LABELS, "instance": "192.0.2.20:9100"},
                    "scrapeInterval": "15s",
                },
            ]

        def query(self, expression, at):
            if 'instance="192.0.2.20:9100"' in expression:
                self.queries.append((expression, at))
                raise PrometheusError("request_failed")
            return super().query(expression, at)

    binding, _ = setup()
    other = replace(
        binding,
        device_id="00000000-0000-4000-8000-000000000099",
        target_labels=MappingProxyType({**LABELS, "instance": "192.0.2.20:9100"}),
    )
    outcomes = collect(TwoTargets(), [binding, other], 1000)
    assert outcomes[0].projection.interfaces and not outcomes[0].projection.held
    assert not outcomes[1].projection.interfaces and outcomes[1].projection.held


def test_empty_binding_scope_requires_no_http():
    client = Client()
    assert collect(client, [], 1000) == ()
    assert client.target_calls == 0


def test_timestamp_only_failure_discards_the_successful_metric_value():
    class TimestampFailure(Client):
        def query(self, expression, at):
            if expression.startswith("timestamp(node_network_mtu_bytes{"):
                self.queries.append((expression, at))
                raise PrometheusError("query_warnings")
            return super().query(expression, at)

    result = collect(TimestampFailure(), [setup()[0]], 1000)[0].projection
    assert result.interfaces[0].mtu is None
    assert result.addresses
    assert any(
        item.reason == "query-failed-node_network_mtu_bytes" for item in result.held
    )
