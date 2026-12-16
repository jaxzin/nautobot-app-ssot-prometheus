"""Native SSoT orchestration for the approved node_exporter inventory graph."""

import json

import structlog
from billiard.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ValidationError
from django.utils import timezone
from nautobot.apps.jobs import ObjectVar
from nautobot.extras.models import ExternalIntegration
from nautobot_ssot.jobs.base import DataSource

from nautobot_ssot_prometheus.native.connection import connection_from_integration
from nautobot_ssot_prometheus.transport import PrometheusClient, PrometheusError

from .collection import _held, collect
from .inventory import prepare
from .metadata import MetadataError, held_entry, load_bindings, validate_schema


class NodeExporterDataSource(DataSource):
    integration = ObjectVar(model=ExternalIntegration)

    class Meta:
        name = "node_exporter to Nautobot (via Prometheus)"
        data_source = "Prometheus node_exporter"
        is_singleton = True
        soft_time_limit = 600
        time_limit = 660

    @classmethod
    def as_form(cls, *args, **kwargs):
        form = super().as_form(*args, **kwargs)
        form.fields.pop("parallel_loading", None)
        return form

    @classmethod
    def validate_data(cls, data, files=None):
        # The native API returns cleaned form fields, so reject the hidden
        # option before the form can silently discard it.
        if isinstance(data, dict) and data.get("parallel_loading"):
            raise ValidationError(
                {"parallel_loading": "Parallel loading is not supported."}
            )
        return super().validate_data(data, files=files)

    def run(self, *args, **kwargs):
        """Keep native Sync execution while restoring its process-wide logging setup."""
        self.integration = kwargs["integration"]
        self.dryrun = kwargs.get("dryrun", True)
        self.held = []
        self.inventory_plan = None
        configuration = structlog.get_config().copy()
        try:
            user = self.job_result.user
            if (
                user is None
                or not user.is_authenticated
                or not user.is_active
                or not ExternalIntegration.objects.restrict(user, "view")
                .filter(pk=self.integration.pk)
                .exists()
            ):
                raise MetadataError("integration-access-denied")
            super().run(*args, **kwargs)
        except (MetadataError, PrometheusError) as error:
            self.held.append(held_entry(error.code))
        except SoftTimeLimitExceeded:
            # Carries no remote data, so it can be reported as its own reason.
            self.held.append(held_entry("time-limit-exceeded"))
        except Exception:  # noqa: BLE001 - sanitize the native job exception boundary
            # Native/third-party exceptions can contain query parameters or secrets.
            # The job boundary reports an allowlisted failure without the exception.
            self.held.append(held_entry("job-execution-failed"))
        finally:
            structlog.configure(**configuration)

        self.create_file(
            "prometheus-held.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "integration_id": str(self.integration.pk),
                    "job_result_id": str(self.job_result.pk),
                    "dryrun": self.dryrun,
                    "held": self.held,
                }
            ),
        )
        if self.held:
            self.fail("Required work remains held; review prometheus-held.json.")

    def sync_data(self, memory_profiling):
        """Prepare one snapshot and delegate comparison/apply to native SSoT."""
        if self.parallel_loading:
            raise MetadataError("parallel-loading-unsupported")
        validate_schema()
        loaded = load_bindings(self.integration.pk)
        # Metadata serializes timestamps at datetime's microsecond resolution.
        # Use that same clock precision so refresh cannot see a rounded-up
        # eligible_since as later than this run's evaluation time.
        self.evaluation_time = timezone.now().timestamp()
        failure = None
        self.prometheus_client = None
        try:
            client = PrometheusClient(connection_from_integration(self.integration))
        except PrometheusError as error:
            failure = error.code
        except Exception:  # noqa: BLE001 - session construction errors may contain secrets
            failure = "client-initialization-failed"
        if failure:
            # Connection failure is failed collection for every valid binding.
            # Empty, incomplete outcomes retain inventory while native DiffSync
            # reports/applies coverage resets; a preview still writes no metadata.
            self.held.append(held_entry(failure))
            self._sync_outcomes(
                tuple(_held(binding, failure) for binding in loaded.bindings),
                memory_profiling,
            )
            return
        with client:
            self.prometheus_client = client
            outcomes = collect(client, loaded.bindings, self.evaluation_time)
            self._sync_outcomes(outcomes, memory_profiling)

    def _sync_outcomes(self, outcomes, memory_profiling):
        self.inventory_plan = prepare(self.integration, outcomes, self)
        try:
            super().sync_data(memory_profiling)
        finally:
            self._retain_held(self.inventory_plan.held)
        if not self.dryrun:
            # Refresh is reporting only; it cannot erase failures from apply.
            self._retain_held(self.inventory_plan.refresh().held)

    def _retain_held(self, entries):
        for entry in entries:
            if entry not in self.held:
                self.held.append(entry)

    def load_source_adapter(self):
        self.source_adapter = self.inventory_plan.source_adapter

    def load_target_adapter(self):
        self.target_adapter = self.inventory_plan.target_adapter
        # SSoT invokes this before checking dryrun when enable_metadata_for is set.
        # Our four pre-provisioned types carry provenance; never create a fifth
        # generic timestamp type or mutate its content types during a preview.
        self.target_adapter.get_or_create_metadatatype = validate_schema
