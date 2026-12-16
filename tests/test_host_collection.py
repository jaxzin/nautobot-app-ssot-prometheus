"""Host facts are fresh and confined to the verified Prometheus target."""

from copy import deepcopy
from dataclasses import FrozenInstanceError, replace
from importlib import import_module, util
from types import MappingProxyType

import pytest

from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding
from nautobot_ssot_prometheus.transport import PrometheusError

MODULE = "nautobot_ssot_prometheus.integrations.node_exporter.host_collection"
NOW = 1000
LABELS = {"job": "node", "instance": "192.0.2.10:9100", "site": "lab"}
METRICS = (
    "up",
    "node_scrape_collector_success",
    "node_os_info",
    "node_uname_info",
    "node_memory_MemTotal_bytes",
    "node_cpu_seconds_total",
)


def api():
    assert util.find_spec(MODULE) is not None, "host-facts collector is missing"
    return import_module(MODULE)


def binding():
    return Binding.from_dict(
        "00000000-0000-4000-8000-000000000001",
        {
            "integration_id": "00000000-0000-4000-8000-000000000002",
            "namespace_id": "00000000-0000-4000-8000-000000000003",
            "target_labels": {"job": "node", "instance": "192.0.2.10:9100"},
            "interface_include": [],
            "interface_exclude": [],
        },
    )


def source():
    rows = {
        "up": [({}, 1)],
        "node_scrape_collector_success": [
            ({"collector": name}, 1) for name in ("cpu", "meminfo", "os", "uname")
        ],
        "node_os_info": [
            (
                {
                    "id": "debian",
                    "id_like": "linux",
                    "name": "Debian GNU/Linux",
                    "pretty_name": "Debian GNU/Linux 12 (bookworm)",
                    "version_id": "12",
                    "version": "12 (bookworm)",
                    "version_codename": "bookworm",
                    "build_id": "",
                    "image_id": "",
                    "image_version": "",
                    "variant": "",
                    "variant_id": "",
                },
                1,
            )
        ],
        "node_uname_info": [
            (
                {
                    "sysname": "Linux",
                    "release": "6.1.0-18-amd64",
                    "version": "#1 SMP PREEMPT_DYNAMIC",
                    "machine": "x86_64",
                    "nodename": "fixture-host",
                    "domainname": "(none)",
                },
                1,
            )
        ],
        "node_memory_MemTotal_bytes": [({}, 8589934592)],
        # Non-contiguous CPU labels must be counted, not converted into max+1.
        "node_cpu_seconds_total": [
            ({"cpu": "0", "mode": "idle"}, 10.5),
            ({"cpu": "7", "mode": "idle"}, 0),
        ],
    }
    results = {}
    for metric, values in rows.items():
        vector = {
            "resultType": "vector",
            "result": [
                {
                    "metric": {"__name__": metric, **LABELS, **labels},
                    "value": [NOW, str(value)],
                }
                for labels, value in values
            ],
        }
        results[metric] = vector
        timestamps = deepcopy(vector)
        for row in timestamps["result"]:
            row["metric"].pop("__name__")
            row["value"][1] = "995"
        results[f"{metric}:timestamp"] = timestamps
    return results


class Client:
    """Replace external I/O only; preserve complete standard API vectors."""

    def __init__(self, results=None, failures=(), targets=None):
        self.results = source() if results is None else results
        self.failures = failures
        self.target_rows = (
            targets
            if targets is not None
            else [
                {
                    "labels": LABELS,
                    "scrapeInterval": "15s",
                    "scrapeUrl": "http://never-contact.invalid/metrics",
                }
            ]
        )
        self.queries = []
        self.target_calls = 0

    def targets(self):
        self.target_calls += 1
        if "targets" in self.failures:
            raise PrometheusError("fixture-private-error")
        return deepcopy(self.target_rows)

    def query(self, expression, at):
        self.queries.append((expression, at))
        timestamp = expression.startswith("timestamp(")
        selector = expression[10:-1] if timestamp else expression
        metric = selector.split("{", 1)[0]
        key = f"{metric}:timestamp" if timestamp else metric
        if key in self.failures:
            raise PrometheusError("fixture-private-error")
        # Constrain this fake to the approved expressions, including CPU mode.
        expected = binding().selector(metric)
        if metric == "node_cpu_seconds_total":
            expected = expected[:-1] + ',mode="idle"}'
        assert selector == expected
        return deepcopy(self.results[key])


def collect(client=None, bindings=None, at=NOW):
    return api().collect_hosts(
        Client() if client is None else client,
        [binding()] if bindings is None else bindings,
        at,
    )


def assert_held(result):
    assert result.facts is None
    assert result.held
    assert all(item.interface is None and item.address is None for item in result.held)
    assert "fixture-private" not in repr(result.held)


def test_collects_native_os_and_os_visible_resources_with_exact_api_queries():
    client = Client()
    outcomes = collect(client)
    assert isinstance(outcomes, tuple) and len(outcomes) == 1
    result = outcomes[0]
    assert result.binding == binding() and result.held == ()
    assert result.facts == api().HostFacts(
        "debian",
        "Debian GNU/Linux",
        "12",
        2,
        8589934592,
        "x86_64",
        "6.1.0-18-amd64",
    )
    assert client.target_calls == 1 and len(client.queries) == 12
    assert all(at == NOW for _, at in client.queries)
    for metric in METRICS:
        expression = binding().selector(metric)
        if metric == "node_cpu_seconds_total":
            expression = expression[:-1] + ',mode="idle"}'
        assert (expression, NOW) in client.queries
        assert (f"timestamp({expression})", NOW) in client.queries
    with pytest.raises(FrozenInstanceError):
        result.facts.cpu_threads = 99
    with pytest.raises(FrozenInstanceError):
        result.facts = None


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("age", [45.001, -0.001, float("nan"), float("inf")])
def test_stale_or_invalid_source_timestamp_holds_the_entire_host(metric, age):
    results = source()
    results[f"{metric}:timestamp"]["result"][0]["value"][1] = str(NOW - age)
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize("age", [0, 45])
def test_freshness_includes_current_scrape_and_exact_three_interval_boundary(age):
    results = source()
    for metric in METRICS:
        for row in results[f"{metric}:timestamp"]["result"]:
            row["value"][1] = str(NOW - age)
    assert collect(Client(results))[0].facts.cpu_threads == 2


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("suffix", ["", ":timestamp"])
def test_query_failure_is_sanitized_and_holds_all_host_facts(metric, suffix):
    result = collect(Client(failures={metric + suffix}))[0]
    assert_held(result)
    assert any(item.reason == f"query-failed-{metric}" for item in result.held)


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "matrix", "unpaired", "wrong-target"]
)
def test_malformed_or_ambiguous_vectors_cannot_produce_partial_facts(metric, defect):
    results = source()
    if defect == "missing":
        results[metric]["result"] = []
        results[f"{metric}:timestamp"]["result"] = []
    elif defect == "duplicate":
        results[metric]["result"].append(deepcopy(results[metric]["result"][0]))
    elif defect == "matrix":
        results[metric]["resultType"] = "matrix"
    elif defect == "unpaired":
        results[f"{metric}:timestamp"]["result"].pop()
    else:
        # Match binding labels but violate an additional active-target label.
        for key in (metric, f"{metric}:timestamp"):
            results[key]["result"][0]["metric"]["site"] = "wrong"
            results[key]["result"][0]["metric"]["device"] = "private-label"
    result = collect(Client(results))[0]
    assert_held(result)
    assert "private-label" not in repr(result.held)


@pytest.mark.parametrize("collector", ["cpu", "meminfo", "os", "uname"])
@pytest.mark.parametrize("defect", ["missing", "zero", "nan", "duplicate"])
def test_each_required_collector_must_have_one_success(collector, defect):
    results = source()
    for key in (
        "node_scrape_collector_success",
        "node_scrape_collector_success:timestamp",
    ):
        rows = results[key]["result"]
        row = next(row for row in rows if row["metric"]["collector"] == collector)
        if defect == "missing":
            rows.remove(row)
        elif defect == "duplicate":
            extra = deepcopy(row)
            extra["metric"]["extra"] = "conflict"
            rows.append(extra)
        elif not key.endswith(":timestamp"):
            row["value"][1] = "0" if defect == "zero" else "NaN"
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize("metric", ["up", "node_os_info", "node_uname_info"])
@pytest.mark.parametrize("value", ["0", "2", "NaN", "+Inf", "-1"])
def test_health_and_info_gauges_must_equal_one(metric, value):
    results = source()
    results[metric]["result"][0]["value"][1] = value
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize(
    "metric", ["up", "node_os_info", "node_uname_info", "node_memory_MemTotal_bytes"]
)
def test_distinct_rows_still_require_singleton_host_identity(metric):
    results = source()
    for key in (metric, f"{metric}:timestamp"):
        extra = deepcopy(results[key]["result"][0])
        extra["metric"]["extra"] = "conflict"
        results[key]["result"].append(extra)
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize(
    "value", ["0", "-1", "1.5", "NaN", "+Inf", "-Inf", "bad", True]
)
def test_ram_must_be_finite_positive_integer_bytes(value):
    results = source()
    results["node_memory_MemTotal_bytes"]["result"][0]["value"][1] = value
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize(
    "metric,label",
    [
        ("node_os_info", "id"),
        ("node_os_info", "name"),
        ("node_os_info", "version_id"),
        ("node_uname_info", "machine"),
        ("node_uname_info", "release"),
    ],
)
@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "   ",
        "bad\nvalue",
        "bad\x7fvalue",
        "bad\x85value",
        "bad\u202evalue",
        "x" * 256,
    ],
)
def test_required_native_labels_must_be_nonempty_sane_strings(metric, label, value):
    results = source()
    for key in (metric, f"{metric}:timestamp"):
        labels = results[key]["result"][0]["metric"]
        if value is None:
            labels.pop(label)
        else:
            labels[label] = value
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize(
    "defect",
    [
        "missing-cpu",
        "blank-cpu",
        "invalid-cpu",
        "duplicate-cpu",
        "wrong-mode",
        "negative",
        "nan",
        "inf",
    ],
)
def test_raw_idle_cpu_series_require_unique_valid_ids_and_finite_counters(defect):
    results = source()
    for key in ("node_cpu_seconds_total", "node_cpu_seconds_total:timestamp"):
        row = results[key]["result"][1]
        if defect == "missing-cpu":
            row["metric"].pop("cpu")
        elif defect == "blank-cpu":
            row["metric"]["cpu"] = ""
        elif defect == "invalid-cpu":
            row["metric"]["cpu"] = "all"
        elif defect == "duplicate-cpu":
            row["metric"]["cpu"] = "0"
            row["metric"]["extra"] = "conflict"
        elif defect == "wrong-mode":
            row["metric"]["mode"] = "user"
        elif not key.endswith(":timestamp"):
            row["value"][1] = {"negative": "-1", "nan": "NaN", "inf": "+Inf"}[defect]
    assert_held(collect(Client(results))[0])


@pytest.mark.parametrize("at", [True, "1000", -1, float("nan"), float("inf"), 10**400])
def test_invalid_evaluation_time_holds_before_any_requests(at):
    client = Client()
    assert_held(collect(client, at=at)[0])
    assert client.target_calls == 0 and client.queries == []


def test_empty_bindings_do_not_contact_prometheus():
    client = Client()
    assert collect(client, []) == ()
    assert client.target_calls == 0 and client.queries == []


def test_mixed_integrations_hold_before_any_requests():
    other = replace(binding(), integration_id="00000000-0000-4000-8000-000000000009")
    client = Client()
    results = collect(client, [binding(), other])
    assert all(item.held[0].reason == "mixed-integration-bindings" for item in results)
    assert client.target_calls == 0 and client.queries == []


@pytest.mark.parametrize(
    "defect",
    [
        "duplicate-device",
        "shared-target",
        "missing-target",
        "ambiguous-target",
        "invalid-interval",
        "targets-failed",
    ],
)
def test_target_and_device_binding_must_be_unique_before_metric_queries(defect):
    client = Client()
    bindings = [binding()]
    if defect == "duplicate-device":
        bindings.append(binding())
    elif defect == "shared-target":
        bindings.append(
            replace(binding(), device_id="00000000-0000-4000-8000-000000000009")
        )
    elif defect == "missing-target":
        client.target_rows = []
    elif defect == "ambiguous-target":
        client.target_rows.append(deepcopy(client.target_rows[0]))
    elif defect == "invalid-interval":
        client.target_rows[0]["scrapeInterval"] = "0s"
    else:
        client.failures = {"targets"}
    for item in collect(client, bindings):
        assert_held(item)
    assert client.queries == []


def test_failed_host_does_not_block_independent_host_or_reuse_last_success():
    other = replace(
        binding(),
        device_id="00000000-0000-4000-8000-000000000009",
        target_labels=MappingProxyType({"job": "node", "instance": "192.0.2.20:9100"}),
    )

    class TwoHosts(Client):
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
                raise PrometheusError("fixture-private-error")
            return super().query(expression, at)

    good, failed = collect(TwoHosts(), [binding(), other])
    assert good.facts.cpu_threads == 2 and good.held == ()
    assert failed.binding == other
    assert_held(failed)
    next_result = collect(Client(failures={"up"}))[0]
    assert_held(next_result)
    assert good.facts.cpu_threads == 2  # Prior immutable observation remains intact.
