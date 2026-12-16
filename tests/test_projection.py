from copy import deepcopy

import pytest

from nautobot_ssot_prometheus.integrations.node_exporter.bindings import (
    Binding,
    select_target,
)
from nautobot_ssot_prometheus.integrations.node_exporter.projection import project

LABELS = {"job": "node", "instance": "192.0.2.10:9100"}
NOW = 1000


def setup():
    binding = Binding.from_dict(
        "00000000-0000-4000-8000-000000000001",
        {
            "integration_id": "00000000-0000-4000-8000-000000000002",
            "namespace_id": "00000000-0000-4000-8000-000000000003",
            "target_labels": LABELS,
            "interface_include": ["eth*", "lo"],
            "interface_exclude": ["veth*"],
        },
    )
    return binding, select_target(
        binding, [{"labels": LABELS, "scrapeInterval": "15s"}]
    )


def vectors(rows):
    return {
        "resultType": "vector",
        "result": [
            {"metric": {**LABELS, **labels}, "value": [NOW, str(value)]}
            for labels, value in rows
        ],
    }


def data():
    observations = {
        "up": [({}, 1)],
        "node_scrape_collector_success": [
            ({"collector": "netclass"}, 1),
            ({"collector": "netdev"}, 1),
        ],
        "node_network_info": [
            ({"device": "eth0", "address": "02:00:00:00:00:01"}, 1),
            ({"device": "lo", "address": "00:00:00:00:00:00"}, 1),
        ],
        "node_network_mtu_bytes": [
            ({"device": "eth0"}, 1500),
            ({"device": "lo"}, 65536),
        ],
        "node_network_protocol_type": [
            ({"device": "eth0"}, 1),
            ({"device": "lo"}, 772),
        ],
        "node_network_address_info": [
            ({"device": "eth0", "address": "192.0.2.10", "netmask": "24"}, 1),
            ({"device": "lo", "address": "127.0.0.1", "netmask": "8"}, 1),
        ],
    }
    result = {}
    for metric, rows in observations.items():
        result[metric] = vectors(rows)
        result[f"{metric}:timestamp"] = vectors([(labels, 995) for labels, _ in rows])
    return result


def run(source=None):
    return project(*setup(), data() if source is None else source, at=NOW)


def test_projects_observed_fields_not_operational_link_state():
    result = run()
    assert not result.held
    assert [(item.name, item.type, item.mtu) for item in result.interfaces] == [
        ("eth0", "other", 1500),
        ("lo", "virtual", 65536),
    ]
    assert result.interfaces[0].mac_address == "02:00:00:00:00:01"
    assert [
        (item.interface, item.address, item.prefix_length) for item in result.addresses
    ] == [("eth0", "192.0.2.10", 24)]
    assert result.interfaces_complete and result.addresses_complete


@pytest.mark.parametrize("health", ["up", "netclass"])
def test_required_collection_failure_blocks_dependent_data(health):
    source = data()
    if health == "up":
        source["up"]["result"][0]["value"][1] = "0"
    else:
        source["node_scrape_collector_success"]["result"][0]["value"][1] = "0"
    result = run(source)
    assert not result.interfaces and not result.addresses
    assert result.held and not result.interfaces_complete


def test_address_failure_does_not_block_interface_projection():
    source = data()
    source["node_scrape_collector_success"]["result"][1]["value"][1] = "0"
    result = run(source)
    assert len(result.interfaces) == 2
    assert not result.addresses and not result.addresses_complete
    assert result.interfaces_complete


def test_evaluation_timestamp_does_not_hide_stale_sample():
    source = data()
    source["node_network_info:timestamp"]["result"][0]["value"][1] = "900"
    result = run(source)
    assert result.held and not result.interfaces_complete
    assert "eth0" not in [item.name for item in result.interfaces]


@pytest.mark.parametrize("value", ["NaN", "Inf", "-1", "1500.5", "65537"])
def test_invalid_optional_mtu_holds_field_not_interface(value):
    source = data()
    source["node_network_mtu_bytes"]["result"][0]["value"][1] = value
    result = run(source)
    assert result.interfaces[0].mtu is None
    assert any(item.reason == "invalid-mtu" for item in result.held)
    assert len(result.addresses) == 1


def test_missing_optional_values_do_not_erase_facts():
    source = data()
    for name in ("node_network_mtu_bytes", "node_network_protocol_type"):
        del source[name]
        del source[f"{name}:timestamp"]
    result = run(source)
    assert result.interfaces[0].mtu is None
    assert not result.held


def test_empty_address_enumeration_is_allowed_but_empty_interfaces_is_not():
    source = data()
    source["node_network_address_info"] = vectors([])
    source["node_network_address_info:timestamp"] = vectors([])
    assert run(source).addresses_complete
    source["node_network_info"] = vectors([])
    source["node_network_info:timestamp"] = vectors([])
    assert not run(source).interfaces_complete


def test_duplicate_interface_identity_is_not_chosen_arbitrarily():
    source = data()
    duplicate = deepcopy(source["node_network_info"]["result"][0])
    duplicate["metric"]["address"] = "02:00:00:00:00:02"
    source["node_network_info"]["result"].append(duplicate)
    stamp = deepcopy(duplicate)
    stamp["value"][1] = "995"
    source["node_network_info:timestamp"]["result"].append(stamp)
    result = run(source)
    assert "eth0" not in [item.name for item in result.interfaces]
    assert result.held


@pytest.mark.parametrize(
    "address,mask", [("::1", "128"), ("fe80::1", "64"), ("169.254.20.10", "16")]
)
def test_host_local_addresses_are_excluded(address, mask):
    source = data()
    for metric in ("node_network_address_info", "node_network_address_info:timestamp"):
        source[metric]["result"][0]["metric"].update(address=address, netmask=mask)
    result = run(source)
    assert not result.addresses and not result.held
    assert len(result.interfaces) == 2


def test_unmatched_interface_is_visible_and_excluded_interface_is_not_failure():
    source = data()
    for metric in ("node_network_info", "node_network_info:timestamp"):
        source[metric]["result"][0]["metric"]["device"] = "br0"
    result = run(source)
    assert any(
        item.interface == "br0" and item.reason == "unmatched-interface-selection"
        for item in result.held
    )


def test_foreign_target_series_cannot_be_imported():
    source = data()
    source["node_network_info"]["result"][0]["metric"]["instance"] = "192.0.2.99:9100"
    result = run(source)
    assert result.held and "eth0" not in [item.name for item in result.interfaces]


def test_stale_conflicting_collector_does_not_leave_success_authoritative():
    source = data()
    source["node_scrape_collector_success"]["result"].append(
        {
            "metric": {**LABELS, "collector": "netclass", "unexpected": "duplicate"},
            "value": [NOW, "0"],
        }
    )
    source["node_scrape_collector_success:timestamp"]["result"].append(
        {
            "metric": {**LABELS, "collector": "netclass", "unexpected": "duplicate"},
            "value": [NOW, "900"],
        }
    )
    result = run(source)
    assert not result.interfaces and not result.addresses
    assert not result.interfaces_complete


@pytest.mark.parametrize("change", ["mask", "value", "stale"])
def test_invalid_duplicate_address_holds_identity_not_just_bad_row(change):
    source = data()
    sample = deepcopy(source["node_network_address_info"]["result"][0])
    sample["metric"]["netmask"] = "bad" if change == "mask" else "25"
    if change == "value":
        sample["value"][1] = "NaN"
    stamp = deepcopy(sample)
    stamp["value"][1] = "900" if change == "stale" else "995"
    source["node_network_address_info"]["result"].append(sample)
    source["node_network_address_info:timestamp"]["result"].append(stamp)
    result = run(source)
    assert not result.addresses and not result.addresses_complete


def test_stale_duplicate_interface_does_not_leave_other_identity_authoritative():
    source = data()
    sample = deepcopy(source["node_network_info"]["result"][0])
    sample["metric"]["address"] = "02:00:00:00:00:02"
    stamp = deepcopy(sample)
    stamp["value"][1] = "900"
    source["node_network_info"]["result"].append(sample)
    source["node_network_info:timestamp"]["result"].append(stamp)
    assert "eth0" not in [item.name for item in run(source).interfaces]


def test_stale_netdev_does_not_suppress_healthy_interfaces():
    source = data()
    source["node_scrape_collector_success:timestamp"]["result"][1]["value"][1] = "900"
    result = run(source)
    assert result.interfaces and result.interfaces_complete
    assert not result.addresses and not result.addresses_complete


@pytest.mark.parametrize("address", ["fe80::1", "127.0.0.1", "::1", "169.254.1.1"])
def test_duplicate_excluded_addresses_do_not_hold_eligible_inventory(address):
    source = data()
    for metric in ("node_network_address_info", "node_network_address_info:timestamp"):
        first = source[metric]["result"][0]
        first["metric"]["address"] = address
        duplicate = deepcopy(first)
        duplicate["metric"]["netmask"] = "bad"
        source[metric]["result"].append(duplicate)
    result = run(source)
    assert not result.held
    assert result.addresses_complete
