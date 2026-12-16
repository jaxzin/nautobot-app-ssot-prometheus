"""Native SSoT Job execution; only the external HTTP boundary is synthetic."""

import json
from importlib.util import find_spec
from unittest.mock import patch
from urllib.parse import urlsplit

import requests
from django.contrib.contenttypes.models import ContentType
from nautobot.core.testing import TransactionTestCase, run_job_for_testing
from nautobot.dcim.models import Device, Platform, SoftwareVersion
from nautobot.extras.models import ExternalIntegration, FileProxy, Job, ObjectMetadata
from nautobot.users.models import ObjectPermission
from nautobot_ssot.models import Sync

from integration_tests.fixtures import native_fixture
from integration_tests.test_host_inventory import provision_host_schema
from integration_tests.test_job import PrometheusHTTP


class HostHTTP(PrometheusHTTP):
    def get(self, url, *, params=None, **kwargs):
        if urlsplit(url).path.endswith("/targets") or self.fail:
            return super().get(url, params=params, **kwargs)
        at = float(params["time"])
        self.times.append(at)
        query = params["query"]
        timestamp = query.startswith("timestamp(")
        metric = query.removeprefix("timestamp(").split("{", 1)[0]
        labels = {"job": "node", "instance": "test-target"}
        rows = {
            "up": [({}, 1)],
            "node_scrape_collector_success": [
                ({"collector": name}, 1) for name in ("cpu", "meminfo", "os", "uname")
            ],
            "node_os_info": [
                ({"id": "debian", "name": "Debian GNU/Linux", "version_id": "13"}, 1)
            ],
            "node_uname_info": [({"machine": "x86_64", "release": "6.12.107"}, 1)],
            "node_memory_MemTotal_bytes": [({}, 16702894080)],
            "node_cpu_seconds_total": [
                ({"cpu": str(n), "mode": "idle"}, 42) for n in range(8)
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


class HostJobTests(TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.assertIsNotNone(
            find_spec("nautobot_ssot_prometheus.integrations.node_exporter.host_jobs"),
            "native host-facts Job is missing",
        )
        from nautobot_ssot_prometheus.integrations.node_exporter.host_jobs import (
            NodeExporterHostFactsDataSource,
        )

        self.fx = native_fixture()
        provision_host_schema()
        self.job_model, _ = Job.objects.get_or_create(
            module_name="nautobot_ssot_prometheus.integrations.node_exporter.host_jobs",
            job_class_name="NodeExporterHostFactsDataSource",
            defaults={"name": NodeExporterHostFactsDataSource.name, "enabled": True},
        )
        self.permission = ObjectPermission.objects.create(
            name="Synthetic host source view",
            actions=["view"],
            constraints={"pk": str(self.fx.integration.pk)},
        )
        self.permission.object_types.add(
            ContentType.objects.get_for_model(ExternalIntegration)
        )
        self.permission.users.add(self.fx.user)

    def run_import(self, *, http=None, **kwargs):
        with patch("requests.Session.get", side_effect=(http or HostHTTP()).get):
            result = run_job_for_testing(
                self.job_model,
                username=self.fx.user.username,
                job_kwargs={"integration": str(self.fx.integration.pk), **kwargs},
            )
        result.refresh_from_db()
        return result

    def held(self, result):
        file = FileProxy.objects.get(job_result=result, name="prometheus-held.json")
        with file.file.open("rb") as stream:
            return json.load(stream)["held"]

    def test_preview_native_sync_history_then_apply_and_unchanged_repeat(self):
        metadata = list(ObjectMetadata.objects.order_by("pk").values())
        preview = self.run_import()
        self.assertEqual(preview.status, "SUCCESS", self.held(preview))
        self.assertTrue(Sync.objects.get(job_result=preview).dry_run)
        self.assertFalse(Platform.objects.exists())
        self.assertFalse(SoftwareVersion.objects.exists())
        self.assertEqual(metadata, list(ObjectMetadata.objects.order_by("pk").values()))
        applied = self.run_import(dryrun=False)
        self.assertEqual(applied.status, "SUCCESS", self.held(applied))
        self.assertFalse(Sync.objects.get(job_result=applied).dry_run)
        device = Device.objects.get(pk=self.fx.device.pk)
        self.assertEqual(device.cf["host_cpu_threads"], 8)
        self.assertEqual(device.software_version.version, "13")
        stamp = device.last_updated
        again = self.run_import(dryrun=False)
        self.assertEqual(again.status, "SUCCESS", self.held(again))
        device.refresh_from_db()
        self.assertEqual(device.last_updated, stamp)

    def test_connection_failure_fails_job_without_erasing_last_good_inventory(self):
        self.assertEqual(self.run_import(dryrun=False).status, "SUCCESS")
        before = list(Device.objects.values())
        result = self.run_import(http=HostHTTP(fail=True), dryrun=False)
        self.assertEqual(result.status, "FAILURE")
        self.assertEqual(before, list(Device.objects.values()))
        self.assertTrue(self.held(result))
        self.assertNotIn("SOURCE-SECRET-MARKER", json.dumps(self.held(result)))

    def test_no_integration_visibility_fails_before_source_or_inventory_access(self):
        self.permission.delete()
        with patch("requests.Session.get") as source:
            result = run_job_for_testing(
                self.job_model,
                username=self.fx.user.username,
                job_kwargs={
                    "integration": str(self.fx.integration.pk),
                    "dryrun": False,
                },
            )
        result.refresh_from_db()
        self.assertEqual(result.status, "FAILURE")
        source.assert_not_called()
        self.assertEqual(
            [item["reason"] for item in self.held(result)],
            ["integration-access-denied"],
        )
        self.assertFalse(Platform.objects.exists())
