"""Shared native IP identity, exact assignment authority and aggregate lifecycle."""

from dataclasses import replace
from uuid import uuid4

from diffsync.enum import DiffSyncFlags
from django.apps import apps
from django.test import TestCase
from nautobot.dcim.models import Device, Interface
from nautobot.extras.context_managers import web_request_context
from nautobot.extras.management import populate_status_choices
from nautobot.extras.models import ObjectMetadata
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace, Prefix

from integration_tests.fixtures import RawHistory, native_fixture, put_metadata
from nautobot_ssot_prometheus.integrations.node_exporter import lifecycle, metadata
from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding, Target
from nautobot_ssot_prometheus.integrations.node_exporter.inventory import prepare


class MultiDeviceHistory(RawHistory):
    """Synthetic raw scrape evidence with the exact requested target labels."""

    def query(self, expression, at):
        response = super().query(expression, at)
        if 'instance="second-target"' in expression:
            for row in response["result"]:
                row["metric"]["instance"] = "second-target"
        return response


class SharedAddressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        populate_status_choices(apps, None)

    def setUp(self):
        self.fx = native_fixture()
        self.second = Device.objects.create(
            name="second-device",
            device_type=self.fx.dtype,
            role=self.fx.role,
            location=self.fx.location,
            status=self.fx.active,
        )
        value = {
            **self.fx.value,
            "target_labels": {"job": "node", "instance": "second-target"},
        }
        self.second_binding = put_metadata(self.second, "node_exporter binding", value)
        self.other = replace(
            self.fx.outcome,
            binding=Binding.from_dict(str(self.second.pk), value),
            target=Target(value["target_labels"], 30),
        )
        self.outcomes = [self.fx.outcome, self.other]
        from structlog.testing import capture_logs

        self.logs = self.enterContext(capture_logs())

    def plan(self, outcomes=None):
        return prepare(
            self.fx.integration,
            self.outcomes if outcomes is None else outcomes,
            self.fx.job,
        )

    def sync(self, plan):
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        return plan

    def apply(self, outcomes=None):
        return self.sync(self.plan(outcomes))

    def test_shared_identity_has_two_assignments_and_no_holds(self):
        plan = self.apply()
        self.assertEqual(IPAddress.objects.filter(host="192.0.2.10").count(), 1)
        address = IPAddress.objects.get(host="192.0.2.10")
        self.assertEqual(
            IPAddressToInterface.objects.filter(ip_address=address).count(), 2
        )
        self.assertFalse(plan.held)

    def test_mixed_interface_coverage_on_one_device_is_unknown(self):
        outcome = replace(
            self.fx.outcome,
            projection=replace(
                self.fx.projection,
                interfaces=(
                    self.fx.projection.interfaces[0],
                    replace(self.fx.projection.interfaces[0], name="eth1"),
                ),
                addresses=(
                    self.fx.projection.addresses[0],
                    replace(self.fx.projection.addresses[0], interface="eth1"),
                ),
            ),
        )
        self.apply([outcome])
        self.fx.binding_row.value = {
            **self.fx.binding_row.value,
            "interface_exclude": ["eth1"],
        }
        self.fx.binding_row.validated_save()
        included = replace(
            self.fx.outcome,
            binding=Binding.from_dict(
                str(self.fx.device.pk), self.fx.binding_row.value
            ),
        )
        self.apply([included])
        address = IPAddress.objects.get()
        self.assertEqual(self.coverage(address)["coverage"], "unknown")
        self.assertEqual(self.coverage(address)["reason"], "collection-incomplete")
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertEqual(address.status.name, "Active")

    def test_excluded_interfaces_require_complete_participant_history(self):
        self.apply([self.fx.outcome])
        self.fx.binding_row.value = {
            **self.fx.binding_row.value,
            "interface_exclude": ["eth0"],
        }
        self.fx.binding_row.validated_save()
        excluded = replace(
            self.absent(self.fx.outcome),
            binding=Binding.from_dict(
                str(self.fx.device.pk), self.fx.binding_row.value
            ),
        )
        self.apply([excluded])
        address = IPAddress.objects.get()
        self.assertEqual(self.coverage(address)["coverage"], "outside-scope")
        self.assertEqual(self.coverage(address)["reason"], "interface-excluded")

        lifecycle.changes(address).filter(action="create").delete()
        self.apply([excluded])
        self.assertEqual(self.coverage(address)["coverage"], "unknown")
        self.assertEqual(
            self.coverage(address)["reason"], "missing-address-scope-interface"
        )
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")

    def owner(self, address):
        return metadata.address_ownership(address, str(self.fx.integration.pk)).value

    def coverage(self, obj):
        return metadata.read(obj, metadata.COVERAGE, str(self.fx.integration.pk)).value

    def advance(self):
        self.fx.job.evaluation_time += 4000
        self.fx.job.prometheus_client = MultiDeviceHistory(self.fx.job.evaluation_time)

    def absent(self, outcome, *, failed=False):
        return replace(
            outcome,
            projection=replace(
                outcome.projection,
                interfaces=(),
                addresses=(),
                interfaces_complete=not failed,
                addresses_complete=not failed,
            ),
        )

    def detach(self):
        self.apply([self.fx.outcome])
        self.apply()
        self.advance()
        absent = [self.absent(o) for o in self.outcomes]
        self.apply(absent)
        self.assertFalse(IPAddressToInterface.objects.exists())
        return IPAddress.objects.get(), absent

    def test_reversed_repeat_is_unchanged_and_creator_is_deterministic(self):
        self.apply()
        address = IPAddress.objects.get()
        owner = self.owner(address)
        self.assertEqual(
            owner["device_id"], min(str(self.fx.device.pk), str(self.second.pk))
        )
        before = list(ObjectMetadata.objects.order_by("pk").values())
        plan = self.apply(list(reversed(self.outcomes)))
        self.assertFalse(plan.held)
        self.assertEqual(self.owner(address), owner)
        self.assertEqual(before, list(ObjectMetadata.objects.order_by("pk").values()))
        repeat = self.plan()
        self.assertFalse(
            repeat.source_adapter.diff_to(repeat.target_adapter).has_diffs()
        )

    def test_second_device_addition_preserves_original_creator(self):
        self.apply([self.fx.outcome])
        address = IPAddress.objects.get()
        owner = self.owner(address)
        self.assertFalse(self.apply([self.other, self.fx.outcome]).held)
        self.assertEqual(self.owner(address), owner)
        self.assertEqual(IPAddressToInterface.objects.count(), 2)

    def test_mask_changed_after_preview_prevents_new_assignment(self):
        self.apply([self.fx.outcome])
        address = IPAddress.objects.get()
        owner = dict(self.owner(address))
        plan = self.plan()
        self.assertEqual(plan.source_adapter.get_all("ip_address")[0].mask_length, 24)
        self.assertEqual(plan.target_adapter.get_all("ip_address")[0].mask_length, 24)
        with web_request_context(self.fx.user, change_id=uuid4()):
            address.mask_length = 25
            address.validated_save()

        self.sync(plan)
        self.assertFalse(
            IPAddressToInterface.objects.filter(interface__device=self.second).exists()
        )
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertTrue(
            Interface.objects.filter(device=self.second, name="eth0").exists()
        )
        address.refresh_from_db()
        self.assertEqual(address.mask_length, 25)
        self.assertEqual(self.owner(address), owner)
        self.assertTrue(plan.held)

    def test_planned_mask_update_allows_new_assignment(self):
        self.apply([self.fx.outcome])
        outcomes = [
            replace(
                outcome,
                projection=replace(
                    outcome.projection,
                    addresses=(
                        replace(outcome.projection.addresses[0], prefix_length=25),
                    ),
                ),
            )
            for outcome in self.outcomes
        ]
        plan = self.apply(outcomes)
        self.assertEqual(IPAddress.objects.get().mask_length, 25)
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertFalse(plan.held)

    def test_mask_changed_after_preview_does_not_block_absence_only_unlinks(self):
        self.apply()
        self.advance()
        plan = self.plan([self.absent(outcome) for outcome in self.outcomes])
        address = IPAddress.objects.get()
        with web_request_context(self.fx.user, change_id=uuid4()):
            address.mask_length = 25
            address.validated_save()

        self.sync(plan)
        self.assertFalse(IPAddressToInterface.objects.exists())
        address.refresh_from_db()
        self.assertEqual(address.mask_length, 25)
        self.assertEqual(address.status.name, "Active")
        self.assertFalse(plan.held)

    def test_incompatible_masks_hold_both_observations(self):
        other = replace(
            self.other,
            projection=replace(
                self.other.projection,
                addresses=(
                    replace(self.other.projection.addresses[0], prefix_length=25),
                ),
            ),
        )
        plan = self.apply([self.fx.outcome, other])
        self.assertFalse(IPAddress.objects.exists())
        self.assertEqual(
            {
                r["device_id"]
                for r in plan.held
                if r["reason"] == "cross-device-address-conflict"
            },
            {str(self.fx.device.pk), str(self.second.pk)},
        )

    def test_foreign_interface_cannot_supply_assignment_authority(self):
        foreign = Interface.objects.create(
            device=self.second,
            name="eth0",
            type="other",
            status=self.fx.active,
            mtu=9000,
        )
        plan = self.apply()
        self.assertEqual(IPAddress.objects.count(), 1)
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertFalse(
            IPAddressToInterface.objects.filter(interface=foreign).exists()
        )
        self.assertIn("ownership-conflict", {r["reason"] for r in plan.held})

    def test_foreign_ip_is_never_adopted(self):
        address = IPAddress.objects.create(
            address="192.0.2.10/24", parent=self.fx.prefix, status=self.fx.active
        )
        self.assertTrue(self.apply().held)
        self.assertEqual(IPAddress.objects.get().pk, address.pk)
        self.assertFalse(IPAddressToInterface.objects.exists())
        self.assertIsNone(
            metadata.read(address, metadata.OWNERSHIP, str(self.fx.integration.pk))
        )

    def test_recreated_assignment_is_retained_and_reported(self):
        self.apply()
        link = IPAddressToInterface.objects.filter(interface__device=self.second).get()
        interface, address = link.interface, link.ip_address
        link.delete()
        replacement = IPAddressToInterface.objects.create(
            interface=interface, ip_address=address
        )
        self.advance()
        plan = self.apply([self.fx.outcome, self.absent(self.other)])
        self.assertTrue(IPAddressToInterface.objects.filter(pk=replacement.pk).exists())
        self.assertIn("assignment-ownership-conflict", {r["reason"] for r in plan.held})

    def test_failed_interface_write_keeps_independent_assignment(self):
        from unittest.mock import patch

        from django.core.exceptions import ValidationError

        save = Interface.validated_save

        def fail_second(obj, *args, **kwargs):
            if str(obj.device_id) == str(self.second.pk):
                raise ValidationError("synthetic endpoint failure")
            return save(obj, *args, **kwargs)

        with patch.object(Interface, "validated_save", fail_second):
            plan = self.apply()
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertEqual(
            IPAddressToInterface.objects.get().interface.device_id, self.fx.device.pk
        )
        self.assertIn("endpoint-write-failed", {r["reason"] for r in plan.held})

    def test_binding_changed_after_preview_cannot_add_link(self):
        self.apply([self.fx.outcome])
        plan = self.plan()
        self.second_binding.value = {
            **self.second_binding.value,
            "interface_include": ["eno*"],
        }
        self.second_binding.validated_save()
        self.sync(plan)
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertIn("binding-changed", {r["reason"] for r in plan.held})

    def test_creator_changed_after_preview_cannot_add_link(self):
        self.apply([self.fx.outcome])
        plan = self.plan()
        address = IPAddress.objects.get()
        row = metadata.address_ownership(address, str(self.fx.integration.pk))
        row.value = {**row.value, "device_id": str(self.second.pk)}
        row.validated_save()
        self.sync(plan)
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertIn("ownership-conflict", {r["reason"] for r in plan.held})

    def test_same_host_in_distinct_namespaces_has_two_identities(self):
        namespace = Namespace.objects.create(name="second-routing")
        Prefix.objects.create(
            prefix="192.0.2.0/24", namespace=namespace, status=self.fx.active
        )
        self.second_binding.value = {
            **self.second_binding.value,
            "namespace_id": str(namespace.pk),
        }
        self.second_binding.validated_save()
        other = replace(
            self.other,
            binding=Binding.from_dict(str(self.second.pk), self.second_binding.value),
        )
        self.assertFalse(self.apply([self.fx.outcome, other]).held)
        self.assertEqual(IPAddress.objects.count(), 2)
        self.assertEqual(IPAddressToInterface.objects.count(), 2)

    def test_creator_link_disappears_while_other_device_keeps_ip_active(self):
        self.apply([self.fx.outcome])
        self.apply()
        self.advance()
        self.apply([self.absent(self.fx.outcome), self.other])
        address = IPAddress.objects.get()
        self.assertEqual(
            IPAddressToInterface.objects.get().interface.device_id, self.second.pk
        )
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(self.owner(address)["device_id"], str(self.fx.device.pk))

    def test_failed_participant_retains_link_and_reports_unknown_coverage(self):
        self.apply([self.fx.outcome])
        self.apply()
        self.advance()
        self.apply([self.fx.outcome, self.absent(self.other, failed=True)])
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertEqual(self.coverage(IPAddress.objects.get())["coverage"], "unknown")

    def test_missing_raw_history_on_one_device_cannot_borrow_other_devices_evidence(
        self,
    ):
        class MissingSecondHistory(MultiDeviceHistory):
            def query(self, expression, at):
                if (
                    expression.startswith("up{")
                    and 'instance="second-target"' in expression
                ):
                    return {"resultType": "matrix", "result": []}
                return super().query(expression, at)

        self.apply()
        self.advance()
        self.fx.job.prometheus_client = MissingSecondHistory(
            self.fx.job.evaluation_time
        )
        plan = self.apply([self.absent(o) for o in self.outcomes])
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertEqual(
            IPAddressToInterface.objects.get().interface.device_id, self.second.pk
        )
        self.assertEqual(IPAddress.objects.get().status.name, "Active")
        self.assertIn("missing-absence-history", {row["reason"] for row in plan.held})

    def test_changed_scope_retains_participant_link(self):
        self.apply()
        self.advance()
        self.second_binding.value = {
            **self.second_binding.value,
            "interface_include": ["eno*"],
        }
        self.second_binding.validated_save()
        other = replace(
            self.absent(self.other),
            binding=Binding.from_dict(str(self.second.pk), self.second_binding.value),
        )
        self.apply([self.fx.outcome, other])
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertNotEqual(
            self.coverage(IPAddress.objects.get())["coverage"], "covered"
        )

    def test_final_unlinks_then_deprecation_then_same_id_reappearance(self):
        address, absent = self.detach()
        self.assertEqual(address.status.name, "Active")
        owner = self.owner(address)
        self.apply(absent)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Deprecated")
        self.assertEqual(self.coverage(address)["coverage"], "covered")
        self.apply()
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(IPAddress.objects.get().pk, address.pk)
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertEqual(self.owner(address)["device_id"], owner["device_id"])
        self.assertEqual(
            self.owner(address)["created_by_job_id"], owner["created_by_job_id"]
        )

    def test_missing_native_membership_history_prevents_final_absence(self):
        address, absent = self.detach()
        lifecycle.changes(address).filter(action="create").delete()
        self.apply(absent)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(self.coverage(address)["coverage"], "unknown")

    def test_missing_provenance_history_prevents_final_absence(self):
        address, absent = self.detach()
        interface = Interface.objects.get(device=self.second)
        row = metadata.read(
            interface, metadata.ASSIGNMENTS, str(self.fx.integration.pk)
        )
        lifecycle.changes(row).filter(action="create").delete()
        self.apply(absent)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(self.coverage(address)["coverage"], "unknown")

    def test_removed_participant_binding_prevents_final_absence(self):
        address, absent = self.detach()
        self.second_binding.delete()
        self.apply([absent[0]])
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertNotEqual(self.coverage(address)["coverage"], "covered")

    def test_failed_participant_cannot_block_positive_restoration(self):
        address, absent = self.detach()
        self.apply(absent)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Deprecated")
        self.apply([self.fx.outcome, self.absent(self.other, failed=True)])
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertEqual(self.coverage(address)["coverage"], "unknown")

    def test_deprecation_rechecks_all_participant_bindings_after_preview(self):
        address, absent = self.detach()
        plan = self.plan(absent)
        self.assertEqual(
            plan.source_adapter.get_all("ip_address")[0].status, "Deprecated"
        )
        self.second_binding.value = {
            **self.second_binding.value,
            "target_labels": {"job": "node", "instance": "changed-target"},
        }
        self.second_binding.validated_save()
        self.sync(plan)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertTrue(plan.held)

    def test_deprecation_rechecks_history_after_preview(self):
        address, absent = self.detach()
        plan = self.plan(absent)
        lifecycle.changes(address).filter(action="create").delete()
        self.sync(plan)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertTrue(plan.held)

    def test_changed_detached_binding_cannot_recover_old_absence_after_wait(self):
        address, absent = self.detach()
        self.second_binding.value = {
            **self.second_binding.value,
            "interface_include": ["eth0"],
        }
        self.second_binding.validated_save()
        absent[1] = replace(
            absent[1],
            binding=Binding.from_dict(str(self.second.pk), self.second_binding.value),
        )
        self.apply(absent)
        self.advance()
        self.apply(absent)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(self.coverage(address)["coverage"], "unknown")

    def test_missing_intermediate_membership_cannot_erase_second_participant(self):
        self.apply([self.fx.outcome])
        self.apply()
        self.advance()
        self.apply([self.fx.outcome, self.absent(self.other)])
        address = IPAddress.objects.get()
        for change in lifecycle.changes(address):
            if any(
                item.get("id") == str(Interface.objects.get(device=self.second).pk)
                for item in change.object_data_v2.get("interfaces", [])
            ):
                change.delete()
        absent = [self.absent(o) for o in self.outcomes]
        self.apply(absent)
        self.apply(absent)
        address.refresh_from_db()
        self.assertEqual(address.status.name, "Active")
        self.assertEqual(self.coverage(address)["coverage"], "unknown")

    def test_short_window_does_not_remove_any_assignment(self):
        self.apply()
        self.fx.job.evaluation_time += 1800
        self.fx.job.prometheus_client = MultiDeviceHistory(self.fx.job.evaluation_time)
        self.apply([self.absent(o) for o in self.outcomes])
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertEqual(IPAddress.objects.get().status.name, "Active")

    def test_interface_ownership_changed_after_preview_prevents_new_assignment(self):
        self.apply(
            [
                replace(
                    self.other, projection=replace(self.other.projection, addresses=())
                )
            ]
        )
        plan = self.plan()
        interface = Interface.objects.get(device=self.second)
        metadata.read(
            interface, metadata.OWNERSHIP, str(self.fx.integration.pk)
        ).delete()
        self.sync(plan)
        self.assertFalse(
            IPAddressToInterface.objects.filter(interface=interface).exists()
        )
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertTrue(plan.held)

    def test_new_parent_after_preview_blocks_address_and_assignment_writes(self):
        plan = self.plan()
        Prefix.objects.create(
            prefix="192.0.2.0/25", namespace=self.fx.namespace, status=self.fx.active
        )
        self.sync(plan)
        self.assertFalse(IPAddress.objects.exists())
        self.assertFalse(IPAddressToInterface.objects.exists())
        self.assertTrue(plan.held)

    def test_failed_address_write_does_not_create_assignments(self):
        from unittest.mock import patch

        from django.core.exceptions import ValidationError

        with patch.object(
            IPAddress,
            "validated_save",
            side_effect=ValidationError("synthetic failure"),
        ):
            plan = self.apply()
        self.assertEqual(Interface.objects.count(), 2)
        self.assertFalse(IPAddress.objects.exists())
        self.assertFalse(IPAddressToInterface.objects.exists())
        self.assertIn("endpoint-write-failed", {r["reason"] for r in plan.held})

    def test_replaced_owned_ip_after_preview_cannot_be_adopted(self):
        self.apply([self.fx.outcome])
        plan = self.plan()
        address = IPAddress.objects.get()
        owner = dict(self.owner(address))
        # Even a copied creator marker cannot transfer this preview's identity.
        address.delete()
        replacement = IPAddress.objects.create(
            address="192.0.2.10/24", parent=self.fx.prefix, status=self.fx.active
        )
        put_metadata(replacement, metadata.OWNERSHIP, owner)
        self.sync(plan)
        self.assertFalse(
            IPAddressToInterface.objects.filter(ip_address=replacement).exists()
        )
        self.assertTrue(plan.held)

    def test_parent_namespace_changed_after_preview_is_held(self):
        self.apply()
        address = IPAddress.objects.get()
        plan = self.plan([self.fx.outcome, self.absent(self.other, failed=True)])
        namespace = Namespace.objects.create(name="moved-routing")
        prefix = Prefix.objects.create(
            prefix="192.0.2.0/24", namespace=namespace, status=self.fx.active
        )
        address.parent = prefix
        address.validated_save()
        self.sync(plan)
        address.refresh_from_db()
        self.assertEqual(address.parent_id, prefix.pk)
        self.assertEqual(IPAddressToInterface.objects.count(), 2)
        self.assertTrue(plan.held)

    def test_moved_interface_cannot_receive_old_device_coverage(self):
        self.apply()
        plan = self.plan([self.absent(self.fx.outcome, failed=True), self.other])
        interface = Interface.objects.get(device=self.fx.device)
        before = self.coverage(interface)
        interface.device = self.second
        interface.name = "eth1"
        interface.validated_save()
        self.sync(plan)
        self.assertEqual(self.coverage(interface), before)
        self.assertTrue(plan.held)

    def test_new_ip_replaced_between_creation_and_linking_is_not_adopted(self):
        from unittest.mock import patch

        from nautobot_ssot_prometheus.integrations.node_exporter.diffsync import (
            NativeAssignment,
        )

        create = NativeAssignment.create
        replaced = []

        def replace_before_link(adapter, ids, attrs):
            if not replaced:
                original = IPAddress.objects.get()
                owner = dict(self.owner(original))
                original.delete()
                replacement = IPAddress.objects.create(
                    address="192.0.2.10/24",
                    parent=self.fx.prefix,
                    status=self.fx.active,
                )
                put_metadata(replacement, metadata.OWNERSHIP, owner)
                replaced.append(replacement.pk)
            return create(adapter, ids, attrs)

        with patch.object(NativeAssignment, "create", side_effect=replace_before_link):
            plan = self.apply()
        self.assertTrue(replaced)
        self.assertFalse(IPAddressToInterface.objects.exists())
        self.assertTrue(plan.held)

    def test_recreated_owned_interface_after_preview_is_not_adopted(self):
        self.apply(
            [
                replace(
                    self.other, projection=replace(self.other.projection, addresses=())
                )
            ]
        )
        plan = self.plan()
        interface = Interface.objects.get(device=self.second)
        owner = dict(
            metadata.ownership(
                interface, str(self.fx.integration.pk), str(self.second.pk)
            ).value
        )
        interface.delete()
        replacement = Interface.objects.create(
            device=self.second, name="eth0", type="other", status=self.fx.active
        )
        put_metadata(replacement, metadata.OWNERSHIP, owner)
        self.sync(plan)
        self.assertFalse(
            IPAddressToInterface.objects.filter(interface=replacement).exists()
        )
        self.assertEqual(IPAddressToInterface.objects.count(), 1)
        self.assertTrue(plan.held)
