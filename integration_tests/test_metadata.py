"""Metadata preflight against real native Nautobot models."""

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from nautobot.dcim.models import Device, Interface
from nautobot.extras.management import populate_status_choices
from nautobot.extras.models import MetadataType, ObjectMetadata
from nautobot.ipam.models import IPAddress


class MetadataPreflightTests(TestCase):
    def provision(self):
        definitions = {
            "node_exporter binding": [Device],
            "node_exporter ownership": [Interface, IPAddress],
            "node_exporter assignment ownership": [Interface],
            "node_exporter coverage": [Device, Interface, IPAddress],
        }
        for name, models in definitions.items():
            item = MetadataType.objects.create(name=name, data_type="json")
            item.content_types.set(
                ContentType.objects.get_for_model(model) for model in models
            )

    def test_preflight_reads_existing_schema_without_writes(self):
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            validate_schema,
        )

        self.provision()
        before = list(MetadataType.objects.order_by("pk").values())
        types = validate_schema()
        self.assertEqual(len(types), 4)
        self.assertEqual(before, list(MetadataType.objects.order_by("pk").values()))
        self.assertFalse(ObjectMetadata.objects.exists())

    def test_missing_schema_does_not_create_it(self):
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            MetadataError,
            validate_schema,
        )

        before = MetadataType.objects.count()
        with self.assertRaises(MetadataError):
            validate_schema()
        self.assertEqual(before, MetadataType.objects.count())

    def test_wrong_native_data_type_is_rejected_not_repaired(self):
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            MetadataError,
            validate_schema,
        )

        self.provision()
        item = MetadataType.objects.get(name="node_exporter binding")
        item.data_type = "text"
        item.save()
        with self.assertRaises(MetadataError):
            validate_schema()
        item.refresh_from_db()
        self.assertEqual(item.data_type, "text")

    def test_missing_content_type_is_rejected_not_repaired(self):
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            MetadataError,
            validate_schema,
        )

        self.provision()
        item = MetadataType.objects.get(name="node_exporter coverage")
        item.content_types.clear()
        with self.assertRaises(MetadataError):
            validate_schema()
        self.assertFalse(item.content_types.exists())


class BindingLoadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        populate_status_choices(apps, None)

    def test_all_address_scope_namespaces_must_exist_without_metadata_writes(self):
        from uuid import uuid4

        from nautobot.ipam.models import Namespace

        from integration_tests.fixtures import native_fixture
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            load_bindings,
        )

        fx = native_fixture()
        namespace = Namespace.objects.create(name="scoped-routing")
        rules = [
            {
                "namespace_id": str(namespace.pk),
                "interface_include": ["eth*"],
                "prefixes": ["192.0.2.0/24"],
            },
            {
                "namespace_id": str(uuid4()),
                "interface_include": ["br-*"],
                "prefixes": ["172.17.0.0/16"],
            },
        ]
        fx.binding_row.value = {**fx.value, "address_scopes": rules}
        fx.binding_row.validated_save()
        before = list(ObjectMetadata.objects.order_by("pk").values())
        result = load_bindings(fx.integration.pk)
        self.assertFalse(result.bindings)
        self.assertEqual(
            [row["reason"] for row in result.held], ["missing-binding-reference"]
        )
        self.assertEqual(before, list(ObjectMetadata.objects.order_by("pk").values()))
        rules.pop()
        fx.binding_row.value = {**fx.value, "address_scopes": rules}
        fx.binding_row.validated_save()
        self.assertEqual(len(load_bindings(fx.integration.pk).bindings), 1)

    def test_invalid_row_is_reported_without_discarding_another_device(self):
        from integration_tests.fixtures import native_fixture, put_metadata
        from nautobot_ssot_prometheus.integrations.node_exporter.metadata import (
            load_bindings,
        )

        fx = native_fixture()
        other = Device.objects.create(
            name="other",
            device_type=fx.dtype,
            role=fx.role,
            location=fx.location,
            status=fx.active,
        )
        put_metadata(other, "node_exporter binding", {})
        result = load_bindings(fx.integration.pk)
        self.assertEqual(result.bindings, (fx.binding,))
        self.assertTrue(any(row["device_id"] == str(other.pk) for row in result.held))

    def test_duplicate_ownership_holds_one_record_without_aborting_snapshot(self):
        from integration_tests.fixtures import native_fixture, put_metadata
        from nautobot_ssot_prometheus.integrations.node_exporter.inventory import (
            prepare,
        )

        fx = native_fixture()
        interface = Interface.objects.create(
            device=fx.device, name="eth0", type="other", status=fx.active
        )
        owner = {
            "schema_version": 1,
            "integration_id": str(fx.integration.pk),
            "device_id": str(fx.device.pk),
            "created_by_job_id": str(fx.result.pk),
            "lifecycle_change_id": None,
        }
        put_metadata(interface, "node_exporter ownership", owner)
        # Corrupt persisted data can bypass native model clean(), but must not
        # become authority or abort other bindings when subsequently read.
        ObjectMetadata.objects.create(
            metadata_type=MetadataType.objects.get(name="node_exporter ownership"),
            assigned_object=interface,
            scoped_fields=[],
            _value=owner,
        )
        plan = prepare(fx.integration, [fx.outcome], fx.job)
        self.assertTrue(plan.held)
        self.assertFalse(IPAddress.objects.exists())
