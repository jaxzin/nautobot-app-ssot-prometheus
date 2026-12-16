"""Real ORM/DiffSync host-fact updates preserve unrelated Device inventory."""

from dataclasses import replace
from importlib.util import find_spec
from uuid import uuid4

from diffsync.enum import DiffSyncFlags
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from nautobot.dcim.models import Device, Interface, Platform, SoftwareVersion
from nautobot.extras.context_managers import web_request_context
from nautobot.extras.management import populate_status_choices
from nautobot.extras.models import CustomField, MetadataType, ObjectMetadata

from integration_tests.fixtures import native_fixture
from nautobot_ssot_prometheus.integrations.node_exporter.host_collection import (
    CollectedHost,
    HostFacts,
)
from nautobot_ssot_prometheus.integrations.node_exporter.projection import Held

FIELDS = (
    "platform",
    "software_version",
    "custom_fields.host_cpu_threads",
    "custom_fields.host_memory_usable_bytes",
    "custom_fields.host_architecture",
    "custom_fields.host_kernel_release",
)
OWNER = "node_exporter host facts ownership"


def provision_host_schema():
    device_type = ContentType.objects.get_for_model(Device)
    owner = MetadataType.objects.create(name=OWNER, data_type="json")
    owner.content_types.add(device_type)
    for key, kind in (
        ("host_cpu_threads", "integer"),
        ("host_memory_usable_bytes", "integer"),
        ("host_architecture", "text"),
        ("host_kernel_release", "text"),
        ("purchase_seller", "text"),
    ):
        field = CustomField.objects.create(key=key, label=key, type=kind)
        field.content_types.add(device_type)


class HostInventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        populate_status_choices(apps, None)

    def setUp(self):
        self.fx = native_fixture()
        provision_host_schema()
        self.fx.device.cf["purchase_seller"] = "private receipt retained"
        self.fx.device.serial = "existing-serial"
        self.fx.device.validated_save()
        self.interface = Interface.objects.create(
            device=self.fx.device,
            name="tailscale0",
            type="virtual",
            status=self.fx.active,
            mtu=1280,
        )
        self.facts = HostFacts(
            "debian",
            "Debian GNU/Linux",
            "13",
            8,
            16702894080,
            "x86_64",
            "6.12.107+deb13-amd64",
        )
        self.outcome = CollectedHost(self.fx.binding, self.facts, ())

    def plan(self, outcomes=None):
        module = "nautobot_ssot_prometheus.integrations.node_exporter.host_inventory"
        self.assertIsNotNone(find_spec(module), "native host-fact writer is missing")
        from nautobot_ssot_prometheus.integrations.node_exporter.host_inventory import (
            prepare,
        )

        return prepare(self.fx.integration, outcomes or [self.outcome], self.fx.job)

    def apply(self, outcomes=None):
        plan = self.plan(outcomes)
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        return plan

    def snapshot(self):
        return [
            list(model.objects.order_by("pk").values())
            for model in (
                Device,
                Interface,
                Platform,
                SoftwareVersion,
                ObjectMetadata,
                MetadataType,
            )
        ]

    def test_preview_writes_no_inventory_catalog_or_metadata(self):
        before = self.snapshot()
        plan = self.plan()
        plan.source_adapter.diff_to(plan.target_adapter)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(plan.held)

    def test_apply_native_os_and_custom_fields_preserves_purchase_identity_and_interface(
        self,
    ):
        interface_before = list(Interface.objects.values())
        plan = self.apply()
        self.assertFalse(plan.held)
        device = Device.objects.get(pk=self.fx.device.pk)
        self.assertEqual(device.platform.name, "Debian GNU/Linux")
        self.assertEqual(device.software_version.version, "13")
        self.assertEqual(device.software_version.platform_id, device.platform_id)
        self.assertEqual(device.software_version.status.name, "Active")
        self.assertEqual(device.cf["host_cpu_threads"], 8)
        self.assertEqual(device.cf["host_memory_usable_bytes"], 16702894080)
        self.assertEqual(device.cf["host_architecture"], "x86_64")
        self.assertEqual(device.cf["host_kernel_release"], "6.12.107+deb13-amd64")
        self.assertEqual(device.cf["purchase_seller"], "private receipt retained")
        self.assertEqual(
            (device.name, device.serial, device.device_type_id),
            ("test-device", "existing-serial", self.fx.dtype.pk),
        )
        self.assertEqual(interface_before, list(Interface.objects.values()))
        row = device.associated_object_metadata.get(metadata_type__name=OWNER)
        self.assertEqual(row.scoped_fields, [])
        self.assertEqual(
            row.value,
            {
                "schema_version": 1,
                "integration_id": str(self.fx.integration.pk),
                "target_labels": dict(self.fx.binding.target_labels),
                "job_result_id": str(self.fx.result.pk),
                "field_paths": list(FIELDS),
            },
        )

    def test_repeat_unchanged_and_source_changes_replace_only_owned_facts(self):
        self.apply()
        before = self.snapshot()
        self.apply()
        self.assertEqual(before, self.snapshot())
        changed = replace(
            self.facts,
            cpu_threads=16,
            memory_usable_bytes=33306845184,
            os_version="14",
            kernel_release="6.14",
        )
        self.apply([replace(self.outcome, facts=changed)])
        device = Device.objects.get(pk=self.fx.device.pk)
        self.assertEqual(
            (device.cf["host_cpu_threads"], device.software_version.version), (16, "14")
        )
        self.assertEqual(device.cf["purchase_seller"], "private receipt retained")

    def test_failed_or_stale_collection_retains_last_good_facts(self):
        self.apply()
        before = self.snapshot()
        plan = self.apply(
            [replace(self.outcome, facts=None, held=(Held("host-collection-failed"),))]
        )
        self.assertEqual(before, self.snapshot())
        self.assertEqual(
            [entry["reason"] for entry in plan.held], ["host-collection-failed"]
        )

    def test_preexisting_unowned_fact_is_not_adopted_even_when_equal_to_source(self):
        self.fx.device.cf["host_cpu_threads"] = 8
        self.fx.device.validated_save()
        before = self.snapshot()
        plan = self.apply()
        self.assertEqual(before, self.snapshot())
        self.assertTrue(
            any(
                entry["reason"] == "host-facts-ownership-conflict"
                for entry in plan.held
            )
        )

    def test_foreign_or_malformed_ownership_is_not_overwritten(self):
        self.apply()
        row = self.fx.device.associated_object_metadata.get(metadata_type__name=OWNER)
        for change in (
            {"integration_id": str(uuid4())},
            {"field_paths": ["name"]},
            {"schema_version": True},
            {"job_result_id": str(uuid4())},
        ):
            with self.subTest(change=change):
                original = row.value
                row.value = {**original, **change}
                row.validated_save()
                before = self.snapshot()
                plan = self.apply(
                    [replace(self.outcome, facts=replace(self.facts, cpu_threads=16))]
                )
                self.assertEqual(before, self.snapshot())
                self.assertTrue(plan.held)
                row.value = original
                row.validated_save()

    def test_binding_changed_after_plan_prevents_catalog_or_device_writes(self):
        plan = self.plan()
        value = self.fx.binding_row.value
        value["target_labels"] = {"job": "node", "instance": "other-target"}
        self.fx.binding_row.value = value
        self.fx.binding_row.validated_save()
        before = self.snapshot()
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        self.assertEqual(before, self.snapshot())
        self.assertTrue(
            any(entry["reason"] == "binding-changed" for entry in plan.held)
        )

    def test_missing_or_wrong_field_schema_does_not_repair_it(self):
        CustomField.objects.filter(key="host_cpu_threads").delete()
        before = self.snapshot()
        module = "nautobot_ssot_prometheus.integrations.node_exporter.host_inventory"
        self.assertIsNotNone(find_spec(module), "native host-fact writer is missing")
        from nautobot_ssot_prometheus.integrations.node_exporter.host_inventory import (
            prepare,
        )
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            MetadataError,
        )

        with self.assertRaises(MetadataError):
            prepare(self.fx.integration, [self.outcome], self.fx.job)
        self.assertEqual(before, self.snapshot())

    def test_invalid_binding_at_apply_preserves_inventory(self):
        plan = self.plan()
        self.fx.binding_row.value = {
            "integration_id": str(self.fx.integration.pk),
            "target_labels": dict(self.fx.binding.target_labels),
        }
        self.fx.binding_row.validated_save()
        before = self.snapshot()
        with web_request_context(self.fx.user, context="job", change_id=uuid4()):
            plan.source_adapter.sync_to(
                plan.target_adapter, flags=DiffSyncFlags.CONTINUE_ON_FAILURE
            )
        self.assertEqual(before, self.snapshot())
        self.assertTrue(plan.held)

    def test_competing_attribute_claim_preserves_owned_facts(self):
        self.apply()
        definition = MetadataType.objects.create(
            name="Synthetic other owner", data_type="json"
        )
        definition.content_types.add(ContentType.objects.get_for_model(Device))
        # SSoT 4.6.1 can persist synced attribute names, including CF keys.
        ObjectMetadata.objects.create(
            metadata_type=definition,
            assigned_object=self.fx.device,
            scoped_fields=["host_cpu_threads"],
            value={"source": "other"},
        )
        before = self.snapshot()
        plan = self.apply(
            [replace(self.outcome, facts=replace(self.facts, cpu_threads=16))]
        )
        self.assertEqual(before, self.snapshot())
        self.assertTrue(plan.held)

    def test_software_version_platform_is_part_of_comparison(self):
        self.apply()
        other = Platform.objects.create(name="Ubuntu")
        wrong = SoftwareVersion.objects.create(
            platform=other, version="13", status=self.fx.active
        )
        # A direct ORM write reproduces an inconsistent existing relationship.
        Device.objects.filter(pk=self.fx.device.pk).update(software_version=wrong)
        self.apply()
        device = Device.objects.get(pk=self.fx.device.pk)
        self.assertEqual(device.software_version.platform_id, device.platform_id)

    def test_apply_locks_existing_binding_and_ownership_rows(self):
        self.apply()
        with CaptureQueriesContext(connection) as queries:
            self.apply(
                [replace(self.outcome, facts=replace(self.facts, cpu_threads=16))]
            )
        locks = [
            query["sql"]
            for query in queries
            if '"extras_objectmetadata"' in query["sql"]
            and "FOR UPDATE" in query["sql"]
        ]
        self.assertTrue(
            locks, "existing metadata authority must be locked during apply"
        )
