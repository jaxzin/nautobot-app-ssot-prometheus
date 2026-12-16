import pytest

from nautobot_ssot_prometheus.integrations.node_exporter.bindings import (
    Binding,
    BindingError,
    select_target,
)

DEVICE = "00000000-0000-4000-8000-000000000001"
INTEGRATION = "00000000-0000-4000-8000-000000000002"
NAMESPACE = "00000000-0000-4000-8000-000000000003"


def value(**changes):
    return {
        "integration_id": INTEGRATION,
        "namespace_id": NAMESPACE,
        "target_labels": {"job": "node", "instance": "192.0.2.10:9100"},
        "interface_include": ["eth*", "lo"],
        "interface_exclude": ["veth*"],
        **changes,
    }


def test_scope_is_explicit_case_sensitive_and_exclusions_win():
    binding = Binding.from_dict(DEVICE, value())
    assert binding.select("eth0") == "included"
    assert binding.select("veth0") == "excluded"
    assert binding.select("ETH0") == "unmatched"
    assert (
        Binding.from_dict(DEVICE, value(interface_include=[])).select("eth0")
        == "unmatched"
    )
    assert (
        Binding.from_dict(DEVICE, value(interface_exclude=["eth*"])).select("eth0")
        == "excluded"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"integration_id": "not-a-uuid"},
        {"target_labels": {}},
        {"target_labels": {"bad-name": "x"}},
        {"target_labels": {"job": ""}},
        {"interface_include": "*"},
        {"interface_exclude": [""]},
        {"interface_include": None},
        {"unknown": True},
    ],
)
def test_bad_bindings_are_safe_errors(changes):
    with pytest.raises(BindingError, match="^invalid-binding$"):
        Binding.from_dict(DEVICE, value(**changes))


def test_missing_patterns_are_rejected():
    data = value()
    del data["interface_include"]
    with pytest.raises(BindingError):
        Binding.from_dict(DEVICE, data)


def test_selector_escapes_values_and_cannot_inject_promql():
    binding = Binding.from_dict(DEVICE, value(target_labels={"job": 'a"\\\nb'}))
    assert binding.selector("up") == 'up{job="a\\"\\\\\\nb"}'
    with pytest.raises(BindingError):
        binding.selector('up} or {job="x"')


def target(labels=None, interval="15s"):
    return {"labels": labels or value()["target_labels"], "scrapeInterval": interval}


def test_exactly_one_target_and_interval():
    binding = Binding.from_dict(DEVICE, value())
    result = select_target(binding, [target(interval="1m30s")])
    assert result.scrape_interval == 90
    assert dict(result.labels) == value()["target_labels"]
    for targets in ([], [target(), target()]):
        with pytest.raises(BindingError, match="^target-count$"):
            select_target(binding, targets)


@pytest.mark.parametrize(
    "interval", ["", "0s", "-1s", "NaNs", "1s1m", "1m1m", None, 15]
)
def test_invalid_target_interval(interval):
    with pytest.raises(BindingError, match="^invalid-scrape-interval$"):
        select_target(Binding.from_dict(DEVICE, value()), [target(interval=interval)])


def test_binding_revision_changes_with_scope_not_dictionary_order():
    left = Binding.from_dict(DEVICE, value())
    right = Binding.from_dict(
        DEVICE,
        value(target_labels=dict(reversed(list(value()["target_labels"].items())))),
    )
    assert left.scope_revision() == right.scope_revision()
    assert (
        left.scope_revision()
        != Binding.from_dict(DEVICE, value(interface_include=["*"])).scope_revision()
    )


SCOPED_NAMESPACE = "00000000-0000-4000-8000-000000000004"


def scope(**changes):
    return {
        "namespace_id": SCOPED_NAMESPACE,
        "interface_include": ["br-*"],
        "prefixes": ["172.17.0.0/16", "2001:db8::/32"],
        **changes,
    }


@pytest.mark.parametrize("host", ["172.17.0.1", "2001:db8::1"])
def test_address_scope_selects_namespace_with_both_interface_and_prefix(host):
    binding = Binding.from_dict(DEVICE, value(address_scopes=[scope()]))
    assert binding._namespace_for("br-test", host) == SCOPED_NAMESPACE


@pytest.mark.parametrize(
    "interface,host",
    [
        ("eth0", "172.17.0.1"),
        ("BR-test", "172.17.0.1"),
        ("br-test", "192.0.2.1"),
        ("br-test", "2001:db9::1"),
    ],
)
def test_address_scope_never_falls_back(interface, host):
    binding = Binding.from_dict(DEVICE, value(address_scopes=[scope()]))
    with pytest.raises(BindingError, match="^unmatched-address-scope$"):
        binding._namespace_for(interface, host)


def test_overlapping_rules_require_one_distinct_namespace():
    rules = [scope(), scope(prefixes=["172.17.0.0/24"])]
    assert (
        Binding.from_dict(DEVICE, value(address_scopes=rules))._namespace_for(
            "br-test", "172.17.0.1"
        )
        == SCOPED_NAMESPACE
    )
    rules[1]["namespace_id"] = NAMESPACE
    with pytest.raises(BindingError, match="^ambiguous-address-scope$"):
        Binding.from_dict(DEVICE, value(address_scopes=rules))._namespace_for(
            "br-test", "172.17.0.1"
        )


def test_empty_scopes_select_nothing_and_absent_scopes_preserve_legacy_behavior():
    with pytest.raises(BindingError, match="^unmatched-address-scope$"):
        Binding.from_dict(DEVICE, value(address_scopes=[]))._namespace_for(
            "eth0", "192.0.2.1"
        )
    assert (
        Binding.from_dict(DEVICE, value())._namespace_for("eth0", "192.0.2.1")
        == NAMESPACE
    )
    # Obtained independently from base 231ab6b: absence checkpoints for bindings
    # without the optional field must survive upgrading the connector.
    assert Binding.from_dict(DEVICE, value()).scope_revision() == (
        "6a075eb20128b0d4bb19b3b096489b84ca753be1f709f15c2e0304a7f45e443e"
    )


@pytest.mark.parametrize(
    "rules",
    [
        None,
        {},
        "invalid",
        [None],
        [{}],
        [scope(unknown=True)],
        [scope(namespace_id="invalid")],
        [scope(interface_include=[])],
        [scope(interface_include=[""])],
        [scope(interface_include="*")],
        [scope(interface_include=None)],
        [scope(prefixes=[])],
        [scope(prefixes=None)],
        [scope(prefixes="172.17.0.0/16")],
        [scope(prefixes=["invalid"])],
        [scope(prefixes=["172.17.0.1/16"])],
        [scope(prefixes=["172.17.0.0"])],
        [scope(prefixes=["2001:db8::%eth0/64"])],
        [scope(prefixes=[4])],
    ],
)
def test_invalid_address_scopes_have_sanitized_errors(rules):
    with pytest.raises(BindingError, match="^invalid-binding$"):
        Binding.from_dict(DEVICE, value(address_scopes=rules))


def test_scope_rules_are_immutable_and_revision_is_order_independent():
    rules = [scope(), scope(namespace_id=NAMESPACE, prefixes=["192.0.2.0/24"])]
    original = Binding.from_dict(DEVICE, value(address_scopes=rules))
    revision = original.scope_revision()
    assert (
        revision
        == Binding.from_dict(DEVICE, value(address_scopes=rules[::-1])).scope_revision()
    )
    rules[0]["interface_include"].append("eth*")
    assert original.scope_revision() == revision
    assert original._namespace_for("br-test", "172.17.0.1") == SCOPED_NAMESPACE
    assert (
        revision
        != Binding.from_dict(DEVICE, value(address_scopes=rules)).scope_revision()
    )
    assert revision != Binding.from_dict(DEVICE, value()).scope_revision()
    rules[0]["namespace_id"] = NAMESPACE
    assert (
        revision
        != Binding.from_dict(DEVICE, value(address_scopes=rules)).scope_revision()
    )


def test_equivalent_rule_members_do_not_reset_revision():
    left = scope(interface_include=["br-*", "eth*"])
    right = scope(interface_include=["eth*", "br-*"], prefixes=left["prefixes"][::-1])
    assert (
        Binding.from_dict(DEVICE, value(address_scopes=[left])).scope_revision()
        == Binding.from_dict(
            DEVICE, value(address_scopes=[right, right])
        ).scope_revision()
    )


@pytest.mark.parametrize(
    "change",
    [
        {"namespace_id": NAMESPACE},
        {"prefixes": ["172.17.0.0/24"]},
        {"interface_include": ["br-test"]},
    ],
)
def test_each_rule_field_edit_resets_revision(change):
    original = Binding.from_dict(DEVICE, value(address_scopes=[scope()]))
    edited = Binding.from_dict(DEVICE, value(address_scopes=[scope(**change)]))
    assert original.scope_revision() != edited.scope_revision()
