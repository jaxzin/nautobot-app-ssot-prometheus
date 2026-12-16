"""Native ORM and real DiffSync tests for ownership, dry-run, and lifecycle."""

from dataclasses import replace
from uuid import UUID, uuid4

from diffsync.enum import DiffSyncFlags
from django.apps import apps
from django.test import TestCase
from nautobot.dcim.models import Interface
from nautobot.extras.context_managers import web_request_context
from nautobot.extras.management import populate_status_choices
from nautobot.extras.models import ObjectChange, ObjectMetadata, Status
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix

from integration_tests.fixtures import RawHistory, native_fixture, put_metadata
from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding
from nautobot_ssot_prometheus.integrations.node_exporter.projection import Held


class InventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        populate_status_choices(apps, None)

    def setUp(self):
        self.fx = native_fixture()
        # Capture DiffSync events without dumping full attribute dictionaries.
        from structlog.testing import capture_logs

        self.logs = self.enterContext(capture_logs())

    def plan(self, outcomes=None):
        from nautobot_ssot_prometheus.integrations.node_exporter.inventory import (
            prepare,
        )

        return prepare(
            self.fx.integration,
            [self.fx.outcome] if outcomes is None else outcomes,
            self.fx.job,
        )

    def apply(self, outcomes=None):
        plan = self.plan(outcomes)
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        return plan

    def test_preview_is_read_only_and_apply_repeat_is_unchanged(self):
        before = (Interface.objects.count(), ObjectMetadata.objects.count())
        plan = self.plan()
        plan.source_adapter.diff_to(plan.target_adapter)
        self.assertEqual(
            before, (Interface.objects.count(), ObjectMetadata.objects.count())
        )
        self.apply()
        interface = Interface.objects.get(device=self.fx.device, name="eth0")
        address = IPAddress.objects.get(host="192.0.2.10")
        self.assertEqual(
            (interface.mtu, str(interface.mac_address)), (1500, "02:00:00:00:00:01")
        )
        self.assertTrue(
            IPAddressToInterface.objects.filter(
                interface=interface, ip_address=address
            ).exists()
        )
        ownership = interface.associated_object_metadata.get(
            metadata_type__name="node_exporter ownership"
        ).value
        marker = ObjectChange.objects.get(pk=ownership["lifecycle_change_id"])
        self.assertEqual(marker.user_id, self.fx.user.pk)
        self.assertEqual(marker.change_context, "job")
        timestamps = (interface.last_updated, address.last_updated)
        metadata = list(ObjectMetadata.objects.order_by("pk").values())
        self.apply()
        interface.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(timestamps, (interface.last_updated, address.last_updated))
        self.assertEqual(metadata, list(ObjectMetadata.objects.order_by("pk").values()))

    def test_unowned_collision_holds_without_adoption(self):
        interface = Interface.objects.create(
            device=self.fx.device,
            name="eth0",
            type="other",
            status=self.fx.active,
            mtu=9000,
        )
        plan = self.apply()
        interface.refresh_from_db()
        self.assertEqual(interface.mtu, 9000)
        self.assertFalse(IPAddress.objects.exists())
        self.assertTrue(
            any(item["reason"] == "ownership-conflict" for item in plan.held)
        )

    def test_missing_prefix_holds_address_but_imports_interface(self):
        self.fx.prefix.delete()
        plan = self.apply()
        self.assertTrue(Interface.objects.filter(name="eth0").exists())
        self.assertFalse(IPAddress.objects.exists())
        self.assertTrue(any(item["reason"] == "missing-prefix" for item in plan.held))

    def test_source_drift_reconciles_but_manual_status_and_type_survive(self):
        self.apply()
        interface = Interface.objects.get(name="eth0")
        with web_request_context(self.fx.user, change_id=uuid4()):
            interface.mtu = 9000
            interface.type = "virtual"
            interface.status = Status.objects.get(name="Decommissioning")
            interface.validated_save()
        self.apply()
        interface.refresh_from_db()
        self.assertEqual(interface.mtu, 1500)
        self.assertEqual(interface.type, "virtual")
        self.assertEqual(interface.status.name, "Decommissioning")

    def test_removed_binding_preserves_inventory_and_records_condition_once(self):
        self.apply()
        interface = Interface.objects.get(name="eth0")
        last_updated = interface.last_updated
        self.fx.binding_row.delete()
        self.apply([])
        interface.refresh_from_db()
        self.assertEqual(interface.last_updated, last_updated)
        coverage = interface.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        )
        self.assertEqual(coverage.value["coverage"], "outside-scope")
        self.assertTrue(IPAddressToInterface.objects.exists())
        stamp = coverage.last_updated
        self.apply([])
        coverage.refresh_from_db()
        self.assertEqual(stamp, coverage.last_updated)

    def test_recreated_link_is_not_adopted(self):
        self.apply()
        old = IPAddressToInterface.objects.get()
        interface, address = old.interface, old.ip_address
        old.delete()
        replacement = IPAddressToInterface.objects.create(
            interface=interface, ip_address=address
        )
        plan = self.apply()
        self.assertTrue(IPAddressToInterface.objects.filter(pk=replacement.pk).exists())
        self.assertTrue(
            any(item["reason"] == "assignment-ownership-conflict" for item in plan.held)
        )

    def test_write_race_holds_without_undoing_independent_records(self):
        plan = self.plan()
        address = IPAddress.objects.create(
            address="192.0.2.10/24", namespace=self.fx.namespace, status=self.fx.active
        )
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        self.assertTrue(Interface.objects.filter(name="eth0").exists())
        self.assertEqual(IPAddress.objects.get().pk, address.pk)
        self.assertFalse(IPAddressToInterface.objects.exists())
        self.assertTrue(plan.held)

    def absent(self):
        projection = replace(self.fx.projection, interfaces=(), addresses=())
        return [replace(self.fx.outcome, projection=projection)]

    def scoped_namespace(self, prefix="192.0.2.0/24"):
        namespace = Namespace.objects.create(name="scoped-routing")
        Prefix.objects.create(prefix=prefix, namespace=namespace, status=self.fx.active)
        return namespace

    def rule(self, namespace=None, *, interfaces=None, prefixes=None):
        return {
            "namespace_id": str((namespace or self.fx.namespace).pk),
            "interface_include": interfaces or ["eth*"],
            "prefixes": prefixes or ["192.0.2.0/24"],
        }

    def set_scopes(self, rules):
        self.fx.binding_row.value = {
            **self.fx.binding_row.value,
            "address_scopes": rules,
        }
        self.fx.binding_row.validated_save()
        self.fx.binding = Binding.from_dict(
            str(self.fx.device.pk), self.fx.binding_row.value
        )
        self.fx.outcome = replace(self.fx.outcome, binding=self.fx.binding)

    def coverage(self, obj):
        return obj.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        ).value

    def test_scoped_same_host_on_two_devices_has_distinct_native_identities(self):
        other_namespace = self.scoped_namespace()
        self.set_scopes([self.rule()])
        other = self.other_device_outcome()
        row = ObjectMetadata.objects.get(
            assigned_object_id=other.binding.device_id,
            metadata_type__name="node_exporter binding",
        )
        row.value = {**row.value, "address_scopes": [self.rule(other_namespace)]}
        row.validated_save()
        other = replace(
            other, binding=Binding.from_dict(other.binding.device_id, row.value)
        )
        outcomes = [self.fx.outcome, other]
        before = (
            Interface.objects.count(),
            IPAddress.objects.count(),
            IPAddressToInterface.objects.count(),
            ObjectMetadata.objects.count(),
        )
        plan = self.plan(outcomes)
        plan.source_adapter.diff_to(plan.target_adapter)
        self.assertEqual(
            before,
            (
                Interface.objects.count(),
                IPAddress.objects.count(),
                IPAddressToInterface.objects.count(),
                ObjectMetadata.objects.count(),
            ),
        )
        plan = self.apply(outcomes)
        self.assertFalse(plan.held)
        self.assertEqual(
            set(
                IPAddress.objects.filter(host="192.0.2.10").values_list(
                    "parent__namespace_id", flat=True
                )
            ),
            {self.fx.namespace.pk, other_namespace.pk},
        )
        self.assertEqual(
            set(
                IPAddressToInterface.objects.values_list(
                    "interface__device_id", "ip_address__parent__namespace_id"
                )
            ),
            {
                (self.fx.device.pk, self.fx.namespace.pk),
                (UUID(other.binding.device_id), other_namespace.pk),
            },
        )
        before = list(ObjectMetadata.objects.order_by("pk").values())
        self.assertFalse(self.apply(outcomes).held)
        self.assertEqual(before, list(ObjectMetadata.objects.order_by("pk").values()))
        repeat = self.plan(outcomes)
        self.assertFalse(
            repeat.source_adapter.diff_to(repeat.target_adapter).has_diffs()
        )

    def test_scoped_same_namespace_uses_only_owned_interfaces(self):
        self.set_scopes([self.rule()])
        other = self.other_device_outcome(held_interface=True)
        plan = self.apply([self.fx.outcome, other])
        self.assertEqual(IPAddress.objects.count(), 1)
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertEqual(
            IPAddressToInterface.objects.get().interface.device_id, self.fx.device.pk
        )
        self.assertIn("ownership-conflict", {row["reason"] for row in plan.held})

    def test_one_device_routes_ipv4_and_ipv6_into_two_namespaces(self):
        namespace = self.scoped_namespace("2001:db8::/32")
        self.set_scopes(
            [
                self.rule(),
                self.rule(namespace, interfaces=["eth1"], prefixes=["2001:db8::/32"]),
            ]
        )
        projection = replace(
            self.fx.projection,
            interfaces=(
                *self.fx.projection.interfaces,
                replace(self.fx.projection.interfaces[0], name="eth1"),
            ),
            addresses=(
                *self.fx.projection.addresses,
                replace(
                    self.fx.projection.addresses[0],
                    interface="eth1",
                    address="2001:db8::1",
                    prefix_length=64,
                ),
            ),
        )
        outcome = replace(self.fx.outcome, projection=projection)
        self.assertFalse(self.apply([outcome]).held)
        self.assertEqual(
            set(
                IPAddressToInterface.objects.values_list(
                    "interface__name", "ip_address__parent__namespace_id"
                )
            ),
            {("eth0", self.fx.namespace.pk), ("eth1", namespace.pk)},
        )
        self.assertEqual(IPAddress.objects.get(host="2001:db8::1").mask_length, 64)
        self.assertFalse(self.apply([outcome]).held)

    def test_unmatched_and_ambiguous_scopes_hold_without_ip_or_link_writes(self):
        namespace = self.scoped_namespace()
        for rules, reason in [
            ([], "unmatched-address-scope"),
            ([self.rule(interfaces=["br-*"])], "unmatched-address-scope"),
            ([self.rule(), self.rule(namespace)], "ambiguous-address-scope"),
        ]:
            with self.subTest(reason=reason, rules=rules):
                self.set_scopes(rules)
                plan = self.apply()
                self.assertFalse(IPAddress.objects.exists())
                self.assertFalse(IPAddressToInterface.objects.exists())
                self.assertIn(reason, {row["reason"] for row in plan.held})

    def test_scoped_prefix_lookup_does_not_use_top_level_namespace(self):
        namespace = self.scoped_namespace("198.51.100.0/24")
        self.set_scopes([self.rule(namespace)])
        plan = self.apply()
        self.assertFalse(IPAddress.objects.exists())
        self.assertIn("missing-prefix", {row["reason"] for row in plan.held})

    def test_mapping_edit_retains_old_identity_and_links_with_coverage(self):
        self.apply()
        old = IPAddress.objects.get()
        link = IPAddressToInterface.objects.get()
        namespace = self.scoped_namespace()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.set_scopes([self.rule(namespace)])
        self.apply()
        old.refresh_from_db()
        self.assertEqual(
            (old.parent.namespace_id, old.status.name), (self.fx.namespace.pk, "Active")
        )
        self.assertTrue(
            IPAddressToInterface.objects.filter(pk=link.pk, ip_address=old).exists()
        )
        self.assertEqual(
            (self.coverage(old)["coverage"], self.coverage(old)["reason"]),
            ("outside-scope", "namespace-outside-scope"),
        )
        self.assertEqual(IPAddress.objects.count(), 2)
        self.assertEqual(
            self.coverage(self.fx.device)["eligible_since"], "1970-01-01T03:53:20+00:00"
        )
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        self.assertTrue(IPAddressToInterface.objects.filter(pk=link.pk).exists())

    def test_unmatched_and_ambiguous_mapping_retain_owned_links_after_healthy_history(
        self,
    ):
        self.apply()
        link = IPAddressToInterface.objects.get()
        namespace = self.scoped_namespace()
        for rules, reason in [
            ([], "unmatched-address-scope"),
            ([self.rule(), self.rule(namespace)], "ambiguous-address-scope"),
        ]:
            with self.subTest(reason=reason):
                self.set_scopes(rules)
                self.apply(self.absent())
                self.fx.job.evaluation_time += 4000
                self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
                self.apply(self.absent())
                self.assertTrue(
                    IPAddressToInterface.objects.filter(pk=link.pk).exists()
                )
                address = IPAddress.objects.get()
                self.assertEqual(address.status.name, "Active")
                self.assertEqual(
                    (
                        self.coverage(address)["coverage"],
                        self.coverage(address)["reason"],
                    ),
                    ("unknown", reason),
                )

    def test_mapping_revision_resets_checkpoint_before_in_scope_link_absence(self):
        namespace = self.scoped_namespace()
        self.set_scopes([self.rule(namespace)])
        self.apply()
        original = IPAddress.objects.get()
        self.assertEqual(original.parent.namespace_id, namespace.pk)
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.set_scopes([self.rule(namespace, interfaces=["eth0"])])
        self.apply(self.absent())
        self.assertTrue(IPAddressToInterface.objects.exists())
        self.assertEqual(
            self.coverage(self.fx.device)["eligible_since"], "1970-01-01T03:53:20+00:00"
        )
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        self.assertFalse(IPAddressToInterface.objects.exists())
        # Native endpoint history preserves the scoped interface after an owned unlink.
        self.apply(self.absent())
        address = IPAddress.objects.get()
        self.assertEqual(address.status.name, "Deprecated")
        self.assertEqual(
            (self.coverage(address)["coverage"], self.coverage(address)["reason"]),
            ("covered", "eligible-collection"),
        )
        self.apply()
        returned = IPAddress.objects.get()
        self.assertEqual(returned.pk, original.pk)
        self.assertEqual(returned.status.name, "Active")
        self.assertEqual(IPAddressToInterface.objects.get().ip_address_id, original.pk)
        self.assertEqual(self.coverage(returned)["coverage"], "covered")

    def detached_scoped_address(self):
        self.set_scopes([self.rule()])
        self.apply()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        self.assertFalse(IPAddressToInterface.objects.exists())
        return IPAddress.objects.get()

    def test_two_scoped_addresses_unlinked_in_one_job_are_later_deprecated(self):
        self.set_scopes([self.rule()])
        outcome = replace(
            self.fx.outcome,
            projection=replace(
                self.fx.projection,
                addresses=(
                    self.fx.projection.addresses[0],
                    replace(self.fx.projection.addresses[0], address="192.0.2.11"),
                ),
            ),
        )
        self.apply([outcome])
        addresses = list(IPAddress.objects.order_by("host"))
        self.assertEqual(len(addresses), 2)
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        self.assertFalse(IPAddressToInterface.objects.exists())

        # Native history coalesces both provenance removals into one snapshot,
        # retaining its first timestamp even though the second unlink is later.
        unlinks = [
            ObjectChange.objects.filter(changed_object_id=address.pk).latest("time")
            for address in addresses
        ]
        self.assertEqual(unlinks[0].request_id, unlinks[1].request_id)
        provenance = ObjectMetadata.objects.get(
            metadata_type__name="node_exporter assignment ownership"
        )
        change = ObjectChange.objects.get(
            changed_object_id=provenance.pk, request_id=unlinks[0].request_id
        )
        self.assertEqual(change.object_data_v2["value"]["assignments"], {})
        self.assertLess(change.time, max(unlink.time for unlink in unlinks))

        self.apply(self.absent())
        for address in addresses:
            with self.subTest(host=str(address.host)):
                address.refresh_from_db()
                self.assertEqual(address.status.name, "Deprecated")
                self.assertEqual(self.coverage(address)["coverage"], "covered")

    def test_same_host_in_two_namespaces_has_independent_disappearance_and_return(self):
        namespace = self.scoped_namespace()
        self.fx.binding_row.value = {
            **self.fx.binding_row.value,
            "interface_include": ["eth*", "br*"],
        }
        self.set_scopes([self.rule(), self.rule(namespace, interfaces=["br*"])])
        projection = replace(
            self.fx.projection,
            interfaces=(
                *self.fx.projection.interfaces,
                replace(self.fx.projection.interfaces[0], name="br0"),
            ),
            addresses=(
                *self.fx.projection.addresses,
                replace(self.fx.projection.addresses[0], interface="br0"),
            ),
        )
        both = replace(self.fx.outcome, projection=projection)
        only_eth0 = replace(
            both, projection=replace(projection, addresses=self.fx.projection.addresses)
        )
        self.apply([both])
        bridge = IPAddress.objects.get(parent__namespace=namespace)
        physical = IPAddress.objects.get(parent__namespace=self.fx.namespace)
        physical_link = IPAddressToInterface.objects.get(ip_address=physical).pk

        class NamespacePresence(RawHistory):
            interfaces = ("eth0", "br0")

            def query(self, expression, at):
                data = super().query(expression, at)
                if expression.startswith("node_network_address_info{"):
                    data["result"] = [
                        {
                            "metric": {
                                "job": "node",
                                "instance": "test-target",
                                "device": name,
                                "address": "192.0.2.10",
                                "netmask": "24",
                            },
                            "values": [
                                [t, "1"] for t in range(int(at) - 3660, int(at) + 1, 30)
                            ],
                        }
                        for name in self.interfaces
                    ]
                return data

        self.fx.job.evaluation_time += 4000
        history = NamespacePresence(self.fx.job.evaluation_time)
        self.fx.job.prometheus_client = history
        # A current projection alone cannot override raw same-namespace presence.
        self.apply([only_eth0])
        self.assertTrue(IPAddressToInterface.objects.filter(ip_address=bridge).exists())
        history.interfaces = ("eth0",)
        self.apply([only_eth0])
        self.assertFalse(
            IPAddressToInterface.objects.filter(ip_address=bridge).exists()
        )
        with self.subTest(stage="detached coverage"):
            self.assertEqual(
                self.plan([only_eth0]).coverage_value(bridge, str(self.fx.device.pk))[
                    "coverage"
                ],
                "covered",
            )

        history.interfaces = ("eth0", "br0")
        self.apply([only_eth0])
        bridge.refresh_from_db()
        self.assertEqual(bridge.status.name, "Active")
        history.interfaces = ("eth0",)
        self.apply([only_eth0])
        bridge.refresh_from_db()
        physical.refresh_from_db()
        with self.subTest(stage="namespace absence"):
            self.assertEqual(bridge.status.name, "Deprecated")
        self.assertEqual(physical.status.name, "Active")
        self.assertTrue(IPAddressToInterface.objects.filter(pk=physical_link).exists())
        self.apply([both])
        bridge.refresh_from_db()
        self.assertEqual(bridge.status.name, "Active")
        self.assertEqual(IPAddress.objects.count(), 2)
        self.assertTrue(
            IPAddressToInterface.objects.filter(
                ip_address_id=bridge.pk, interface__name="br0"
            ).exists()
        )
        self.assertTrue(IPAddressToInterface.objects.filter(pk=physical_link).exists())

    def test_detached_scope_history_missing_or_ambiguous_blocks_preview_and_write(self):
        address = self.detached_scoped_address()
        histories = list(
            ObjectChange.objects.filter(changed_object_id=address.pk).order_by("time")
        )
        occupied = [
            row for row in histories if (row.object_data_v2 or {}).get("interfaces")
        ]
        self.assertTrue(occupied)
        snapshot = occupied[-1]
        original_data = snapshot.object_data_v2
        for interfaces in (None, original_data["interfaces"] * 2):
            with self.subTest(missing=interfaces is None):
                plan = self.plan(self.absent())
                self.assertEqual(
                    plan.source_adapter.get_all("ip_address")[0].status, "Deprecated"
                )
                snapshot.object_data_v2 = {**original_data, "interfaces": interfaces}
                snapshot.save()
                with web_request_context(
                    self.fx.user, context="job", change_id=uuid4()
                ):
                    plan.source_adapter.sync_to(
                        plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
                    )
                address.refresh_from_db()
                self.assertEqual(address.status.name, "Active")
                self.apply(self.absent())
                self.assertEqual(self.coverage(address)["coverage"], "unknown")
                self.assertEqual(
                    self.coverage(address)["reason"], "missing-address-scope-interface"
                )
                snapshot.object_data_v2 = original_data
                snapshot.save()

    def test_detached_scope_history_does_not_survive_a_mapping_checkpoint_reset(self):
        address = self.detached_scoped_address()
        self.set_scopes([self.rule(interfaces=["eth0"])])
        self.apply(self.absent())
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(self.coverage(address)["coverage"], "unknown")

    def test_unassigned_scoped_ip_without_interface_evidence_is_retained(self):
        self.set_scopes([self.rule()])
        self.apply()
        IPAddressToInterface.objects.all().delete()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        address = IPAddress.objects.get()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(
            self.coverage(address)["reason"], "missing-address-scope-interface"
        )

    def test_scoped_collection_failure_keeps_source_hold_and_resets_checkpoint(self):
        self.set_scopes([self.rule()])
        self.apply()
        self.fx.job.evaluation_time += 4000
        failed = replace(
            self.absent()[0],
            projection=replace(
                self.absent()[0].projection,
                held=(Held("collection-failed"),),
                interfaces_complete=False,
                addresses_complete=False,
            ),
        )
        plan = self.apply([failed])
        self.assertIn("collection-failed", {row["reason"] for row in plan.held})
        self.assertTrue(IPAddressToInterface.objects.exists())
        self.assertIsNone(self.coverage(self.fx.device)["eligible_since"])

    def test_confirmed_absence_removes_link_then_later_deprecates_ip_and_return_reactivates(
        self,
    ):
        self.apply()
        self.fx.job.evaluation_time += 4000
        history = RawHistory(self.fx.job.evaluation_time)
        self.fx.job.prometheus_client = history
        self.apply(self.absent())
        interface, address = Interface.objects.get(name="eth0"), IPAddress.objects.get()
        self.assertEqual(interface.status.name, "Decommissioning")
        self.assertFalse(IPAddressToInterface.objects.exists())
        self.assertEqual(address.status.name, "Active")
        self.apply(self.absent())
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Deprecated")
        self.assertTrue(
            all(
                "[" in expression and "timestamp(" not in expression
                for expression in history.queries
            )
        )
        self.apply()
        interface.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(
            (interface.status.name, address.status.name), ("Active", "Active")
        )
        self.assertEqual(IPAddressToInterface.objects.get().ip_address_id, address.pk)

    def test_failed_collection_resets_checkpoint_and_cannot_advance_absence(self):
        self.apply()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        failed = replace(
            self.fx.projection,
            interfaces=(),
            addresses=(),
            held=(Held("collection-failed"),),
            interfaces_complete=False,
            addresses_complete=False,
        )
        self.apply([replace(self.fx.outcome, projection=failed)])
        coverage = self.fx.device.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        )
        self.assertIsNone(coverage.value["eligible_since"])
        self.apply(self.absent())
        self.assertTrue(IPAddressToInterface.objects.exists())
        self.assertEqual(Interface.objects.get(name="eth0").status.name, "Active")

    def test_missing_enumeration_waits_then_reconciles_without_replacing_inventory(
        self,
    ):
        self.assert_enumeration_recovery({"missing_at": 13640}, 13670)

    def test_trailing_missing_enumeration_retains_inventory_until_recovery(self):
        self.assert_enumeration_recovery({"enumeration_gap": (13940, 14000)}, 14030)

    def assert_enumeration_recovery(self, history_options, first_healthy):
        from integration_tests.fixtures import EnumeratedHistory

        self.apply()
        interface = Interface.objects.get(name="eth0")
        address = IPAddress.objects.get()
        link = IPAddressToInterface.objects.get()
        self.fx.job.evaluation_time = 14000
        self.fx.job.prometheus_client = EnumeratedHistory(14000, **history_options)
        plan = self.apply(self.absent())
        self.assertEqual(plan.held, [])
        interface.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(interface.status.name, "Active")
        self.assertEqual(address.status.name, "Active")
        self.assertTrue(IPAddressToInterface.objects.filter(pk=link.pk).exists())

        before_hour = first_healthy + 3570
        self.fx.job.evaluation_time = before_hour
        self.fx.job.prometheus_client = EnumeratedHistory(
            before_hour, **history_options
        )
        self.apply(self.absent())
        interface.refresh_from_db()
        self.assertEqual(interface.status.name, "Active")
        self.assertTrue(IPAddressToInterface.objects.filter(pk=link.pk).exists())

        # One full hour after collection resumes, the same native records
        # can change status rather than being replaced.
        after_hour = first_healthy + 3600
        self.fx.job.evaluation_time = after_hour
        self.fx.job.prometheus_client = EnumeratedHistory(after_hour, **history_options)
        self.apply(self.absent())
        interface.refresh_from_db()
        self.assertEqual(interface.status.name, "Decommissioning")
        self.assertFalse(IPAddressToInterface.objects.filter(pk=link.pk).exists())
        self.apply(self.absent())
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Deprecated")

        self.apply()
        interface.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(interface.status.name, "Active")
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(IPAddressToInterface.objects.get().interface_id, interface.pk)
        self.assertEqual(IPAddressToInterface.objects.get().ip_address_id, address.pk)

    def existing_excluded_address(self, cidr, prefix, *, assigned):
        parent = Prefix.objects.create(
            prefix=prefix, namespace=self.fx.namespace, status=self.fx.active
        )
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            address = IPAddress(address=cidr, parent=parent, status=self.fx.active)
            address.validated_save()
        marker = ObjectChange.objects.filter(changed_object_id=address.pk).latest(
            "time"
        )
        put_metadata(
            address,
            "node_exporter ownership",
            {
                "schema_version": 1,
                "integration_id": str(self.fx.integration.pk),
                "device_id": str(self.fx.device.pk),
                "created_by_job_id": str(self.fx.result.pk),
                "lifecycle_change_id": str(marker.pk),
            },
        )
        link = None
        if assigned:
            interface = Interface.objects.get(name="eth0")
            link = IPAddressToInterface.objects.create(
                interface=interface, ip_address=address
            )
            row = interface.associated_object_metadata.get(
                metadata_type__name="node_exporter assignment ownership"
            )
            value = row.value
            value["assignments"][str(link.pk)] = {
                "ip_address_id": str(address.pk),
                "created_by_job_id": str(self.fx.result.pk),
            }
            row.value = value
            row.validated_save()
        return address, link

    def test_owned_excluded_addresses_retain_assignments_without_absence_queries(self):
        self.apply()
        self.fx.job.evaluation_time += 4000
        history = RawHistory(self.fx.job.evaluation_time)
        self.fx.job.prometheus_client = history
        for cidr, prefix in (
            ("127.0.0.2/8", "127.0.0.0/8"),
            ("::1/128", "::1/128"),
            ("169.254.2.3/16", "169.254.0.0/16"),
            ("fe80::2/64", "fe80::/64"),
        ):
            with self.subTest(address=cidr):
                address, link = self.existing_excluded_address(
                    cidr, prefix, assigned=True
                )
                before = address.last_updated
                plan = self.apply()
                self.assertTrue(
                    IPAddressToInterface.objects.filter(pk=link.pk).exists()
                )
                address.refresh_from_db()
                self.assertEqual(
                    (address.status.name, address.last_updated), ("Active", before)
                )
                coverage = address.associated_object_metadata.get(
                    metadata_type__name="node_exporter coverage"
                ).value
                self.assertEqual(
                    (coverage["coverage"], coverage["reason"]),
                    ("outside-scope", "address-outside-scope"),
                )
                self.assertEqual(history.queries, [])
                self.assertEqual(plan.held, [])

    def test_unassigned_excluded_addresses_are_not_deprecated_or_queried(self):
        self.apply()
        self.fx.job.evaluation_time += 4000
        history = RawHistory(self.fx.job.evaluation_time)
        self.fx.job.prometheus_client = history
        for cidr, prefix in (
            ("127.0.0.2/8", "127.0.0.0/8"),
            ("::1/128", "::1/128"),
            ("169.254.2.3/16", "169.254.0.0/16"),
            ("fe80::2/64", "fe80::/64"),
        ):
            with self.subTest(address=cidr):
                address, _ = self.existing_excluded_address(
                    cidr, prefix, assigned=False
                )
                before = address.last_updated
                plan = self.apply()
                address.refresh_from_db()
                self.assertEqual(
                    (address.status.name, address.last_updated), ("Active", before)
                )
                coverage = address.associated_object_metadata.get(
                    metadata_type__name="node_exporter coverage"
                ).value
                self.assertEqual(
                    (coverage["coverage"], coverage["reason"]),
                    ("outside-scope", "address-outside-scope"),
                )
                self.assertEqual(history.queries, [])
                self.assertEqual(plan.held, [])

    def test_ownership_change_after_preview_blocks_inventory_and_coverage_writes(self):
        from nautobot.extras.models import Tag

        self.apply()
        interface = Interface.objects.get(name="eth0")
        interface.mtu = 9000
        interface.save()
        self.fx.binding_row.delete()
        plan = self.plan([])
        tag, _ = Tag.objects.get_or_create(name="unifi-ssot")
        interface.tags.add(tag)
        before = list(interface.associated_object_metadata.values())
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        interface.refresh_from_db()
        self.assertEqual(interface.mtu, 9000)
        self.assertEqual(before, list(interface.associated_object_metadata.values()))

    def test_missing_history_does_not_block_source_mac_mtu_or_mask_updates(self):
        self.apply()
        interface, address = Interface.objects.get(name="eth0"), IPAddress.objects.get()
        ObjectChange.objects.filter(changed_object_id=interface.pk).delete()
        ObjectChange.objects.filter(changed_object_id=address.pk).delete()
        candidate = replace(
            self.fx.projection.interfaces[0], mtu=9000, mac_address="02:00:00:00:00:02"
        )
        ip = replace(self.fx.projection.addresses[0], prefix_length=25)
        self.apply(
            [
                replace(
                    self.fx.outcome,
                    projection=replace(
                        self.fx.projection, interfaces=(candidate,), addresses=(ip,)
                    ),
                )
            ]
        )
        interface.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(interface.mtu, 9000)
        self.assertEqual(str(interface.mac_address), "02:00:00:00:00:02")
        self.assertEqual(address.mask_length, 25)
        self.assertEqual(address.parent_id, self.fx.prefix.pk)

    def test_description_edit_allows_absence_but_away_and_back_status_history_blocks_it(
        self,
    ):
        self.apply()
        interface = Interface.objects.get(name="eth0")
        with web_request_context(self.fx.user, change_id=uuid4()):
            interface.description = "operator text"
            interface.validated_save()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        interface.refresh_from_db()
        self.assertEqual(interface.status.name, "Decommissioning")
        with web_request_context(self.fx.user, change_id=uuid4()):
            interface.status = self.fx.active
            interface.validated_save()
        with web_request_context(self.fx.user, change_id=uuid4()):
            interface.status = Status.objects.get(name="Decommissioning")
            interface.validated_save()
        self.apply()
        interface.refresh_from_db()
        self.assertEqual(interface.status.name, "Decommissioning")
        self.assertEqual(interface.description, "operator text")

    def test_scope_change_and_historical_warning_hold_absence(self):
        self.apply()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(
            self.fx.job.evaluation_time, fail=True
        )
        plan = self.apply(self.absent())
        self.assertTrue(
            any(row["reason"] == "missing-absence-history" for row in plan.held)
        )
        self.assertTrue(IPAddressToInterface.objects.exists())
        self.fx.job.prometheus_client.fail = False
        value = {**self.fx.binding_row.value, "interface_exclude": ["eth0"]}
        self.fx.binding_row.value = value
        self.fx.binding_row.validated_save()
        from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding

        self.fx.binding = Binding.from_dict(str(self.fx.device.pk), value)
        outcome = replace(self.absent()[0], binding=self.fx.binding)
        self.apply([outcome])
        interface = Interface.objects.get(name="eth0")
        self.assertEqual(interface.status.name, "Active")
        self.assertTrue(IPAddressToInterface.objects.exists())
        self.assertEqual(
            interface.associated_object_metadata.get(
                metadata_type__name="node_exporter coverage"
            ).value["coverage"],
            "outside-scope",
        )

    def test_native_ssot_history_records_real_success_and_failed_writes(self):
        from nautobot_ssot.jobs.base import DataSource
        from nautobot_ssot.models import Sync, SyncLogEntry
        from structlog.testing import capture_logs

        history_job = DataSource()
        history_job.sync = Sync.objects.create(
            source="Prometheus", target="Nautobot", job_result=self.fx.result, diff={}
        )
        plan = self.plan()
        IPAddress.objects.create(
            address="192.0.2.10/24", namespace=self.fx.namespace, status=self.fx.active
        )
        with (
            capture_logs(processors=[history_job._structlog_to_sync_log_entry]),
            web_request_context(self.fx.user, context="job", change_id=uuid4()),
        ):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        entries = SyncLogEntry.objects.filter(sync=history_job.sync)
        self.assertTrue(
            entries.filter(
                action="create", status="success", object_repr__startswith="interface "
            ).exists()
        )
        self.assertTrue(
            entries.filter(
                action="create", status="error", message="ownership-conflict"
            ).exists()
        )
        self.assertTrue(Interface.objects.filter(name="eth0").exists())
        self.assertFalse(IPAddressToInterface.objects.exists())

    def test_second_device_links_existing_same_integration_address(self):
        from nautobot.dcim.models import Device

        from integration_tests.fixtures import put_metadata
        from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding

        self.apply()
        original = IPAddress.objects.get()
        device = Device.objects.create(
            name="second-device",
            device_type=self.fx.dtype,
            role=self.fx.role,
            location=self.fx.location,
            status=self.fx.active,
        )
        value = {
            **self.fx.binding_row.value,
            "target_labels": {"job": "node", "instance": "second-target"},
        }
        put_metadata(device, "node_exporter binding", value)
        binding = Binding.from_dict(str(device.pk), value)
        target = replace(self.fx.target, labels=value["target_labels"])
        plan = self.apply(
            [self.fx.outcome, replace(self.fx.outcome, binding=binding, target=target)]
        )
        self.assertEqual(IPAddress.objects.get().pk, original.pk)
        self.assertTrue(
            IPAddressToInterface.objects.filter(interface__device=device).exists()
        )
        self.assertFalse(plan.held)

    def other_device_outcome(self, *, held_interface=False):
        from nautobot.dcim.models import Device

        from integration_tests.fixtures import put_metadata
        from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding

        device = Device.objects.create(
            name="other-device",
            device_type=self.fx.dtype,
            role=self.fx.role,
            location=self.fx.location,
            status=self.fx.active,
        )
        value = {
            **self.fx.binding_row.value,
            "target_labels": {"job": "node", "instance": "other-target"},
        }
        put_metadata(device, "node_exporter binding", value)
        if held_interface:
            Interface.objects.create(
                device=device,
                name="eth0",
                type="other",
                status=self.fx.active,
                mtu=9000,
            )
        return replace(
            self.fx.outcome,
            binding=Binding.from_dict(str(device.pk), value),
            target=replace(self.fx.target, labels=value["target_labels"]),
        )

    def test_held_interface_on_second_device_does_not_block_owned_address_creation(
        self,
    ):
        other = self.other_device_outcome(held_interface=True)
        independent = replace(self.fx.projection.addresses[0], address="192.0.2.20")
        first = replace(
            self.fx.outcome,
            projection=replace(
                self.fx.projection,
                addresses=(*self.fx.projection.addresses, independent),
            ),
        )
        plan = self.apply([first, other])
        self.assertTrue(IPAddress.objects.filter(host="192.0.2.10").exists())
        self.assertFalse(
            IPAddressToInterface.objects.filter(
                interface__device_id=other.binding.device_id
            ).exists()
        )
        self.assertTrue(
            IPAddressToInterface.objects.filter(
                interface__device=self.fx.device, ip_address__host="192.0.2.20"
            ).exists()
        )
        self.assertEqual(
            Interface.objects.get(device=self.fx.device, name="eth0").mtu, 1500
        )
        self.assertIn("ownership-conflict", {row["reason"] for row in plan.held})

    def test_held_interface_on_second_device_still_blocks_owned_address_update(self):
        self.apply()
        address = IPAddress.objects.get()
        link = IPAddressToInterface.objects.get()
        other = self.other_device_outcome(held_interface=True)
        first = replace(
            self.fx.outcome,
            projection=replace(
                self.fx.projection,
                interfaces=(replace(self.fx.projection.interfaces[0], mtu=9000),),
                addresses=(replace(self.fx.projection.addresses[0], prefix_length=25),),
            ),
        )
        plan = self.apply([other, first])
        address.refresh_from_db()
        self.assertEqual(address.mask_length, 24)
        self.assertEqual(IPAddressToInterface.objects.get().pk, link.pk)
        self.assertEqual(
            Interface.objects.get(device=self.fx.device, name="eth0").mtu, 9000
        )
        self.assertTrue(
            any(row["reason"] == "cross-device-address-conflict" for row in plan.held)
        )

    def test_malformed_coverage_reason_holds_record_and_imports_other_device(self):
        self.apply()
        coverage = self.fx.device.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        )
        coverage.value = {**coverage.value, "reason": []}
        coverage.validated_save()
        other = self.other_device_outcome()
        other = replace(
            other,
            projection=replace(
                other.projection,
                addresses=(
                    replace(other.projection.addresses[0], address="192.0.2.20"),
                ),
            ),
        )
        plan = self.apply([self.fx.outcome, other])
        coverage.refresh_from_db()
        self.assertEqual(coverage.value["reason"], [])
        self.assertTrue(
            any(
                row["reason"] == "invalid-coverage-checkpoint"
                and row["object_id"] == str(self.fx.device.pk)
                for row in plan.held
            )
        )
        self.assertTrue(
            IPAddressToInterface.objects.filter(
                interface__device_id=other.binding.device_id,
                ip_address__host="192.0.2.20",
            ).exists()
        )

    def test_ambiguous_address_with_malformed_owner_holds_and_imports_independent_address(
        self,
    ):
        self.apply()
        address = IPAddress.objects.get()
        link = IPAddressToInterface.objects.get()
        owner = address.associated_object_metadata.get(
            metadata_type__name="node_exporter ownership"
        )
        owner.value = {
            key: value for key, value in owner.value.items() if key != "device_id"
        }
        owner.validated_save()
        before = (owner.value, owner.last_updated, address.last_updated)
        other = self.other_device_outcome(held_interface=True)
        first = replace(
            self.fx.outcome,
            projection=replace(
                self.fx.projection,
                addresses=(
                    *self.fx.projection.addresses,
                    replace(self.fx.projection.addresses[0], address="192.0.2.20"),
                ),
            ),
        )

        plan = self.apply([other, first])

        owner.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(
            (owner.value, owner.last_updated, address.last_updated), before
        )
        self.assertTrue(IPAddressToInterface.objects.filter(pk=link.pk).exists())
        self.assertTrue(
            any(
                row["object_id"] == str(address.pk)
                and row["reason"] == "invalid-metadata-reference"
                for row in plan.held
            )
        )
        self.assertTrue(
            IPAddressToInterface.objects.filter(
                interface__device=self.fx.device, ip_address__host="192.0.2.20"
            ).exists()
        )

    def test_checkpoint_reset_after_preview_blocks_absence_writes(self):
        self.apply()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = RawHistory(self.fx.job.evaluation_time)
        plan = self.plan(self.absent())
        coverage = self.fx.device.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        )
        coverage.value = {
            **coverage.value,
            "eligible_since": None,
            "coverage": "unknown",
            "reason": "collection-incomplete",
        }
        coverage.validated_save()
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        self.assertEqual(Interface.objects.get(name="eth0").status.name, "Active")
        self.assertTrue(IPAddressToInterface.objects.exists())

    def test_invalid_coverage_job_reference_is_held_without_repair(self):
        self.apply()
        coverage = self.fx.device.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        )
        coverage.value = {**coverage.value, "job_result_id": str(uuid4())}
        coverage.validated_save()
        before = coverage.value
        plan = self.apply()
        self.assertTrue(
            any(row["reason"] == "invalid-metadata-reference" for row in plan.held)
        )
        coverage.refresh_from_db()
        self.assertEqual(coverage.value, before)

    def test_malformed_historical_address_is_not_authoritative_absence(self):
        class MalformedHistory(RawHistory):
            def query(self, expression, at):
                result = super().query(expression, at)
                if expression.startswith("node_network_address_info"):
                    result["result"] = [
                        {
                            "metric": {
                                "job": "node",
                                "instance": "test-target",
                                "device": "eth0",
                                "address": "invalid",
                            },
                            "values": [[at, "1"]],
                        }
                    ]
                return result

        self.apply()
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = MalformedHistory(self.fx.job.evaluation_time)
        self.apply(self.absent())
        self.assertTrue(IPAddressToInterface.objects.exists())
