"""Run the actual native job; only Prometheus HTTP responses are substituted."""

import importlib.util
import json
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
import structlog
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from nautobot.core.testing import TransactionTestCase, run_job_for_testing
from nautobot.dcim.models import Interface
from nautobot.extras.models import (
    ExternalIntegration,
    FileProxy,
    Job,
    JobResult,
    MetadataType,
    ObjectChange,
    ObjectMetadata,
    SecretsGroup,
)
from nautobot.ipam.models import IPAddress, IPAddressToInterface
from nautobot.users.models import ObjectPermission
from nautobot_ssot.models import Sync, SyncLogEntry
from rest_framework.test import APIClient

from integration_tests.fixtures import native_fixture


class PrometheusHTTP:
    """Synthetic transport endpoint with evaluation-time aware instant samples."""

    def __init__(self, *, fail=False, absent=False):
        self.fail, self.absent = fail, absent
        self.times = []
        self.calls = 0

    def get(self, url, *, params=None, **kwargs):
        self.calls += 1
        if self.fail:
            raise requests.ConnectionError("SOURCE-SECRET-MARKER")
        labels = {"job": "node", "instance": "test-target"}
        if urlsplit(url).path.endswith("/targets"):
            data = {"activeTargets": [{"labels": labels, "scrapeInterval": "30s"}]}
        else:
            at = float(params["time"])
            self.times.append(at)
            query = params["query"]
            timestamp = query.startswith("timestamp(")
            metric = query.removeprefix("timestamp(").split("{", 1)[0]
            rows = {
                "up": [({}, 1)],
                "node_scrape_collector_success": [
                    ({"collector": "netclass"}, 1),
                    ({"collector": "netdev"}, 1),
                ],
                "node_network_info": [({"device": "lo"}, 1)]
                + (
                    []
                    if self.absent
                    else [({"device": "eth0", "address": "02:00:00:00:00:01"}, 1)]
                ),
                "node_network_mtu_bytes": []
                if self.absent
                else [({"device": "eth0"}, 1500)],
                "node_network_protocol_type": [],
                "node_network_address_info": []
                if self.absent
                else [
                    ({"device": "eth0", "address": "192.0.2.10", "netmask": "24"}, 1)
                ],
            }[metric]
            data = {
                "resultType": "vector",
                "result": [
                    {
                        "metric": {**labels, **extra},
                        "value": [at, str(at if timestamp else value)],
                    }
                    for extra, value in rows
                ],
            }
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"status": "success", "data": data}).encode()
        return response


@override_settings(EXEMPT_VIEW_PERMISSIONS=[])
class JobTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(
            importlib.util.find_spec(
                "nautobot_ssot_prometheus.integrations.node_exporter.jobs"
            ),
            "native DataSource is not implemented",
        )
        from nautobot_ssot_prometheus.integrations.node_exporter.jobs import (
            NodeExporterDataSource,
        )

        self.job_class = NodeExporterDataSource
        self.fx = native_fixture()
        value = self.fx.binding_row.value
        value["interface_exclude"] = ["lo"]
        self.fx.binding_row.value = value
        self.fx.binding_row.validated_save()
        self.job_model, _ = Job.objects.get_or_create(
            module_name="nautobot_ssot_prometheus.integrations.node_exporter.jobs",
            job_class_name="NodeExporterDataSource",
            defaults={"name": NodeExporterDataSource.name, "enabled": True},
        )
        self.integration_permission = ObjectPermission.objects.create(
            name="Synthetic source view",
            actions=["view"],
            constraints={"pk": str(self.fx.integration.pk)},
        )
        self.integration_permission.object_types.add(
            ContentType.objects.get_for_model(ExternalIntegration)
        )
        self.integration_permission.users.add(self.fx.user)

    def assert_source_refused(self, execute):
        # Seed real inventory and a good coverage checkpoint before the refusal.
        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        models = (
            Interface,
            IPAddress,
            IPAddressToInterface,
            ObjectMetadata,
            MetadataType,
        )
        before = [list(model.objects.order_by("pk").values()) for model in models]
        self.fx.integration.remote_url = "https://prometheus.invalid"
        self.fx.integration.extra_config = {"auth_type": "bearer"}
        self.fx.integration.secrets_group = SecretsGroup.objects.create(
            name="synthetic-protected-group"
        )
        self.fx.integration.save()
        with (
            patch.object(
                SecretsGroup,
                "get_secret_value",
                return_value="SYNTHETIC-PROVIDER-MARKER",
            ) as provider,
            patch("requests.Session.get", side_effect=PrometheusHTTP().get) as source,
        ):
            result = execute()
        result.refresh_from_db()
        self.assertEqual(result.status, "FAILURE")
        provider.assert_not_called()
        source.assert_not_called()
        self.assertEqual(
            before, [list(model.objects.order_by("pk").values()) for model in models]
        )
        self.assertFalse(Sync.objects.filter(job_result=result).exists())
        artifact = self.artifact(result)
        self.assertEqual(
            [entry["reason"] for entry in artifact["held"]],
            ["integration-access-denied"],
        )
        output = (
            json.dumps(artifact)
            + str(result.result)
            + str(list(result.job_log_entries.values()))
        )
        self.assertNotIn("SYNTHETIC-PROVIDER-MARKER", output)
        self.assertNotIn("synthetic-protected-group", output)
        return result

    def test_api_known_foreign_integration_uuid_fails_at_execution(self):
        from nautobot.extras.jobs import run_job

        allowed = ExternalIntegration.objects.create(
            name="synthetic-allowed", remote_url="http://allowed.invalid"
        )
        permission = ObjectPermission.objects.create(
            name="Synthetic job run",
            actions=["view", "run"],
            constraints={"pk": str(self.job_model.pk)},
        )
        permission.object_types.add(ContentType.objects.get_for_model(Job))
        permission.users.add(self.fx.user)
        self.job_model.enabled = True
        self.job_model.save()

        def deliver(**kwargs):
            eager = run_job.apply(**kwargs)
            result = JobResult.objects.get(pk=kwargs["task_id"])
            # Match native execute_job's eager-result persistence; production
            # workers persist through the Celery backend instead.
            JobResult._sync_eager_result_to_job_result(result, eager)
            return eager

        def submit():
            self.integration_permission.constraints = {"pk": str(allowed.pk)}
            self.integration_permission.save()
            client = APIClient()
            client.force_authenticate(user=self.fx.user)
            self.assertTrue(
                ExternalIntegration.objects.restrict(self.fx.user, "view")
                .filter(pk=allowed.pk)
                .exists()
            )
            self.assertFalse(
                ExternalIntegration.objects.restrict(self.fx.user, "view")
                .filter(pk=self.fx.integration.pk)
                .exists()
            )
            # Only replace queue delivery: API validation, JobResult creation,
            # deserialization, task execution and permission checks stay native.
            with (
                patch("nautobot.extras.api.views.get_worker_count", return_value=1),
                patch.object(run_job, "apply_async", side_effect=deliver),
            ):
                response = client.post(
                    reverse("extras-api:job-run", kwargs={"pk": self.job_model.pk}),
                    {
                        "data": {
                            "integration": str(self.fx.integration.pk),
                            "dryrun": False,
                        }
                    },
                    format="json",
                )
            self.assertEqual(response.status_code, 201)
            result = JobResult.objects.get(pk=response.data["job_result"]["id"])
            self.assertEqual(result.user_id, self.fx.user.pk)
            return result

        self.assert_source_refused(submit)

    def test_missing_job_result_user_is_refused(self):
        # The native enqueue helper itself requires a user. Exercise our run
        # boundary with a real ownerless JobResult (e.g. after user deletion).
        job = self.job_class()
        job.job_result = JobResult.objects.create(job_model=self.job_model)
        with (
            patch.object(SecretsGroup, "get_secret_value") as provider,
            patch("requests.Session.get", side_effect=PrometheusHTTP().get) as source,
        ):
            job.run(integration=self.fx.integration, dryrun=False)
        self.assertTrue(job._failed)
        provider.assert_not_called()
        source.assert_not_called()
        self.assertFalse(Sync.objects.filter(job_result=job.job_result).exists())
        self.assertFalse(Interface.objects.exists())
        self.assertEqual(
            [entry["reason"] for entry in self.artifact(job.job_result)["held"]],
            ["integration-access-denied"],
        )

    def test_inactive_superuser_is_refused(self):
        def execute():
            self.fx.user.is_active = False
            self.fx.user.is_superuser = True
            self.fx.user.save()
            return JobResult.execute_job(
                job_model=self.job_model,
                user=self.fx.user,
                job_kwargs={
                    "integration": str(self.fx.integration.pk),
                    "dryrun": False,
                },
            )

        self.assert_source_refused(execute)

    def test_active_superuser_without_object_grant_can_import(self):
        self.integration_permission.delete()
        self.fx.user.is_superuser = True
        self.fx.user.save()
        result = self.run_import(dryrun=False)
        self.assertEqual(result.status, "SUCCESS")
        self.assertTrue(Interface.objects.filter(name="eth0").exists())

    def run_import(self, *, http=None, **kwargs):
        http = http or PrometheusHTTP()
        before = structlog.get_config().copy()
        with patch("requests.Session.get", side_effect=http.get):
            result = run_job_for_testing(
                self.job_model,
                username=self.fx.user.username,
                job_kwargs={"integration": str(self.fx.integration.pk), **kwargs},
            )
        result.refresh_from_db()
        self.assertEqual(structlog.get_config(), before)
        return result

    def artifact(self, result):
        artifact = FileProxy.objects.get(job_result=result, name="prometheus-held.json")
        with artifact.file.open("rb") as stream:
            value = json.load(stream)
        self.assertEqual(
            set(value),
            {"schema_version", "integration_id", "job_result_id", "dryrun", "held"},
        )
        self.assertEqual(value["schema_version"], 1)
        self.assertEqual(value["integration_id"], str(self.fx.integration.pk))
        self.assertEqual(value["job_result_id"], str(result.pk))
        for entry in value["held"]:
            self.assertEqual(
                set(entry),
                {
                    "device_id",
                    "model",
                    "object_id",
                    "interface",
                    "address",
                    "reason",
                    "prerequisite",
                    "remediation",
                },
            )
        return value

    def test_default_preview_keeps_inventory_and_metadata_unchanged(self):
        before = list(ObjectMetadata.objects.order_by("pk").values())
        schemas = list(MetadataType.objects.order_by("pk").values())
        http = PrometheusHTTP()
        result = self.run_import(http=http)
        self.assertEqual(result.status, "SUCCESS", self.artifact(result))
        sync = Sync.objects.get(job_result=result)
        self.assertTrue(sync.dry_run)
        self.assertGreater(sync.summary["create"], 0)
        self.assertTrue(sync.diff)
        self.assertFalse(Interface.objects.exists())
        self.assertFalse(IPAddress.objects.exists())
        self.assertEqual(before, list(ObjectMetadata.objects.order_by("pk").values()))
        self.assertEqual(schemas, list(MetadataType.objects.order_by("pk").values()))
        self.assertEqual(len(set(http.times)), 1)
        self.assertEqual(self.artifact(result)["held"], [])

    def test_apply_records_native_history_and_repeat_is_unchanged(self):
        first = self.run_import(dryrun=False)
        self.assertEqual(first.status, "SUCCESS", self.artifact(first))
        interface = Interface.objects.get(name="eth0")
        address = IPAddress.objects.get(host="192.0.2.10")
        self.assertTrue(
            IPAddressToInterface.objects.filter(
                interface=interface, ip_address=address
            ).exists()
        )
        self.assertTrue(
            ObjectChange.objects.filter(
                changed_object_type__model="interface",
                changed_object_id=interface.pk,
                change_context="job",
                user=self.fx.user,
            ).exists()
        )
        self.assertTrue(
            SyncLogEntry.objects.filter(
                sync__job_result=first, action="create", status="success"
            ).exists()
        )
        before = (
            interface.last_updated,
            address.last_updated,
            list(ObjectMetadata.objects.order_by("pk").values()),
        )
        second = self.run_import(dryrun=False)
        self.assertEqual(second.status, "SUCCESS")
        interface.refresh_from_db()
        address.refresh_from_db()
        self.assertEqual(
            before,
            (
                interface.last_updated,
                address.last_updated,
                list(ObjectMetadata.objects.order_by("pk").values()),
            ),
        )
        self.assertEqual(Sync.objects.get(job_result=second).summary["create"], 0)
        self.assertEqual(self.artifact(second)["held"], [])

    def test_required_hold_fails_job_but_keeps_independent_interface(self):
        self.fx.prefix.delete()
        result = self.run_import(dryrun=False)
        self.assertEqual(result.status, "FAILURE")
        self.assertTrue(Interface.objects.filter(name="eth0", mtu=1500).exists())
        self.assertFalse(IPAddress.objects.exists())
        self.assertIn(
            "missing-prefix", [row["reason"] for row in self.artifact(result)["held"]]
        )
        self.assertTrue(
            SyncLogEntry.objects.filter(
                sync__job_result=result, status="success"
            ).exists()
        )

    def test_foreign_interface_is_reported_once_in_preview_and_apply(self):
        interface = Interface.objects.create(
            device=self.fx.device,
            name="eth0",
            type="other",
            status=self.fx.active,
            mtu=9000,
        )
        owner_type = MetadataType.objects.create(
            name="Tailscale observation", data_type="json"
        )
        owner_type.content_types.add(ContentType.objects.get_for_model(Interface))
        owner = ObjectMetadata(
            metadata_type=owner_type, assigned_object=interface, scoped_fields=[]
        )
        owner.value = {"source": "synthetic-tailnet"}
        owner.validated_save()
        before = list(ObjectMetadata.objects.order_by("pk").values())

        for dryrun in (True, False):
            with self.subTest(dryrun=dryrun):
                result = self.run_import(dryrun=dryrun)
                self.assertEqual(result.status, "FAILURE")
                held = self.artifact(result)["held"]
                self.assertEqual(len(held), 1, held)
                self.assertEqual(held[0]["reason"], "ownership-conflict")
                self.assertEqual(held[0]["object_id"], str(interface.pk))
                self.assertEqual(held[0]["interface"], "eth0")
                interface.refresh_from_db()
                self.assertEqual(interface.mtu, 9000)
                self.assertFalse(IPAddress.objects.exists())
                self.assertEqual(
                    before,
                    list(
                        ObjectMetadata.objects.exclude(
                            metadata_type__name="node_exporter coverage"
                        )
                        .order_by("pk")
                        .values()
                    ),
                )

    def test_actual_write_failure_survives_refresh_and_keeps_other_writes(self):
        # Exercise a real database rejection, without replacing native CRUD hooks.
        # This test-only constraint is removed even when job/assertion setup fails.
        with connection.cursor() as cursor:
            cursor.execute(
                "ALTER TABLE ipam_ipaddress ADD CONSTRAINT test_reject_address CHECK (mask_length <> 24)"
            )
        try:
            result = self.run_import(dryrun=False)
        finally:
            with connection.cursor() as cursor:
                cursor.execute(
                    "ALTER TABLE ipam_ipaddress DROP CONSTRAINT test_reject_address"
                )
        self.assertEqual(result.status, "FAILURE")
        self.assertTrue(Interface.objects.filter(name="eth0").exists())
        self.assertFalse(IPAddress.objects.exists())
        self.assertTrue(
            SyncLogEntry.objects.filter(
                sync__job_result=result, status="error"
            ).exists()
        )
        self.assertIn(
            "failed-write", [row["reason"] for row in self.artifact(result)["held"]]
        )

    def test_source_failure_is_sanitized_and_native_failed(self):
        result = self.run_import(http=PrometheusHTTP(fail=True), dryrun=False)
        self.assertEqual(result.status, "FAILURE")
        artifact = self.artifact(result)
        self.assertIn(
            "targets-query-failed", [row["reason"] for row in artifact["held"]]
        )
        self.assertNotIn(
            "SOURCE-SECRET-MARKER",
            json.dumps(artifact)
            + str(result.result)
            + str(list(result.job_log_entries.values())),
        )

    def test_soft_time_limit_is_reported_as_its_own_reason(self):
        from billiard.exceptions import SoftTimeLimitExceeded

        with patch(
            "nautobot_ssot_prometheus.integrations.node_exporter.jobs.collect",
            side_effect=SoftTimeLimitExceeded(),
        ):
            result = self.run_import(dryrun=False)
        self.assertEqual(result.status, "FAILURE")
        self.assertEqual(
            [row["reason"] for row in self.artifact(result)["held"]],
            ["time-limit-exceeded"],
        )

    def test_preview_loads_assignment_history_once_not_per_address(self):
        from nautobot_ssot_prometheus.integrations.node_exporter import (
            shared_addresses,
        )

        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        with patch.object(
            shared_addresses,
            "_load_assignment_history",
            wraps=shared_addresses._load_assignment_history,
        ) as load:
            result = self.run_import(dryrun=True)
        self.assertEqual(result.status, "SUCCESS", self.artifact(result))
        self.assertEqual(load.call_count, 1)

    def test_missing_schema_fails_without_schema_or_inventory_writes(self):
        MetadataType.objects.get(name="node_exporter ownership").delete()
        before = MetadataType.objects.count()
        result = self.run_import()
        self.assertEqual(result.status, "FAILURE")
        self.assertEqual(MetadataType.objects.count(), before)
        self.assertFalse(Interface.objects.exists())
        self.assertIn(
            "missing-metadata-schema",
            [row["reason"] for row in self.artifact(result)["held"]],
        )

    def test_ssot_automatic_metadata_opt_in_cannot_mutate_schema(self):
        config = {
            **settings.PLUGINS_CONFIG,
            "nautobot_ssot": {
                **settings.PLUGINS_CONFIG["nautobot_ssot"],
                "enable_metadata_for": ["NodeExporterDataSource"],
            },
        }
        before = list(MetadataType.objects.order_by("pk").values())
        with override_settings(PLUGINS_CONFIG=config):
            result = self.run_import()
        self.assertEqual(result.status, "SUCCESS")
        self.assertEqual(before, list(MetadataType.objects.order_by("pk").values()))

    def test_parallel_input_is_hidden_and_true_is_safely_rejected(self):
        fields = self.job_class.as_form().fields
        self.assertNotIn("parallel_loading", fields)
        self.assertTrue(fields["dryrun"].initial)
        self.assertEqual(
            fields["integration"].queryset.model, type(self.fx.integration)
        )
        self.assertTrue(self.job_class.is_singleton)
        result = self.run_import(parallel_loading=True, dryrun=False)
        self.assertEqual(result.status, "FAILURE")
        self.assertFalse(Interface.objects.exists())
        self.assertIn(
            "parallel-loading-unsupported",
            [row["reason"] for row in self.artifact(result)["held"]],
        )

    def test_api_validation_rejects_parallel_instead_of_dropping_it(self):
        with self.assertRaises(ValidationError):
            self.job_class.validate_data(
                {
                    "integration": str(self.fx.integration.pk),
                    "dryrun": False,
                    "parallel_loading": True,
                }
            )

    def test_invalid_connection_is_sanitized_before_source_access(self):
        self.fx.integration.remote_url = (
            "https://user:CONNECTION-SECRET-MARKER@prometheus.invalid"
        )
        self.fx.integration.save()
        result = self.run_import(http=PrometheusHTTP(fail=True))
        self.assertEqual(result.status, "FAILURE")
        artifact = self.artifact(result)
        self.assertIn("invalid_url", [row["reason"] for row in artifact["held"]])
        output = (
            json.dumps(artifact)
            + str(result.result)
            + str(list(result.job_log_entries.values()))
        )
        self.assertNotIn("CONNECTION-SECRET-MARKER", output)
        self.assertNotIn("SOURCE-SECRET-MARKER", output)

    def assert_connection_failure_resets_only_coverage(self, reason, marker):
        http = PrometheusHTTP()
        before_metadata = list(ObjectMetadata.objects.order_by("pk").values())
        models = (Interface, IPAddress, IPAddressToInterface)
        before_inventory = [
            list(model.objects.order_by("pk").values()) for model in models
        ]
        coverage = self.fx.device.associated_object_metadata.get(
            metadata_type__name="node_exporter coverage"
        )
        self.assertIsNotNone(coverage.value["eligible_since"])
        preview = self.run_import(http=http)
        self.assertEqual(preview.status, "FAILURE")
        self.assertEqual(
            before_metadata, list(ObjectMetadata.objects.order_by("pk").values())
        )
        result = self.run_import(http=http, dryrun=False)
        self.assertEqual(result.status, "FAILURE")
        coverage.refresh_from_db()
        self.assertIsNone(coverage.value["eligible_since"])
        self.assertEqual(
            (coverage.value["coverage"], coverage.value["reason"]),
            ("unknown", "collection-incomplete"),
        )
        self.assertEqual(
            before_inventory,
            [list(model.objects.order_by("pk").values()) for model in models],
        )
        self.assertEqual(http.calls, 0)
        sync = Sync.objects.get(job_result=result)
        self.assertEqual(set(sync.diff), {"coverage"})
        self.assertTrue(
            SyncLogEntry.objects.filter(
                sync=sync, action="update", status="success"
            ).exists()
        )
        for job_result in (preview, result):
            artifact = self.artifact(job_result)
            self.assertIn(reason, [entry["reason"] for entry in artifact["held"]])
            output = (
                json.dumps(artifact)
                + str(job_result.result)
                + str(list(job_result.job_log_entries.values()))
            )
            self.assertNotIn(marker, output)

    def test_invalid_connection_resets_existing_checkpoint_on_apply_only(self):
        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        self.fx.integration.remote_url = (
            "https://user:CONNECTION-SECRET-MARKER@prometheus.invalid"
        )
        self.fx.integration.save()
        self.assert_connection_failure_resets_only_coverage(
            "invalid_url", "CONNECTION-SECRET-MARKER"
        )

    def test_provider_failure_resets_existing_checkpoint_on_apply_only(self):
        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        self.fx.integration.remote_url = "https://prometheus.invalid"
        self.fx.integration.extra_config = {"auth_type": "bearer"}
        # Empty native group fails before any secret provider can be accessed.
        self.fx.integration.secrets_group = SecretsGroup.objects.create(
            name="synthetic-empty-group"
        )
        self.fx.integration.save()
        self.assert_connection_failure_resets_only_coverage(
            "secret_resolution_failed", "synthetic-empty-group"
        )

    def test_client_construction_failure_resets_checkpoint_safely(self):
        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        with patch(
            "requests.Session", side_effect=RuntimeError("CLIENT-SECRET-MARKER")
        ):
            self.assert_connection_failure_resets_only_coverage(
                "client-initialization-failed", "CLIENT-SECRET-MARKER"
            )

    def test_intentional_exclusion_is_successful_and_retains_inventory(self):
        self.run_import(dryrun=False)
        # Exclude eth0 intentionally: it is retained outside scope, not a failure.
        value = self.fx.binding_row.value
        value["interface_include"] = ["lo"]
        value["interface_exclude"] = ["eth*"]
        self.fx.binding_row.value = value
        self.fx.binding_row.validated_save()
        result = self.run_import(dryrun=False)
        self.assertEqual(result.status, "SUCCESS", self.artifact(result))
        self.assertTrue(Interface.objects.filter(name="eth0").exists())
        self.assertEqual(self.artifact(result)["held"], [])

    def test_pending_absence_is_successful_and_retains_inventory(self):
        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        result = self.run_import(http=PrometheusHTTP(absent=True), dryrun=False)
        self.assertEqual(result.status, "SUCCESS", self.artifact(result))
        self.assertTrue(
            Interface.objects.filter(name="eth0", status__name="Active").exists()
        )
        self.assertTrue(IPAddressToInterface.objects.exists())
        self.assertEqual(self.artifact(result)["held"], [])
