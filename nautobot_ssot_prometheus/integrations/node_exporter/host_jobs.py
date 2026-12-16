"""Independent native SSoT Job for Device host facts collected by Prometheus."""

from django.utils import timezone
from nautobot_ssot.jobs.base import DataSource

from nautobot_ssot_prometheus.native.connection import connection_from_integration
from nautobot_ssot_prometheus.transport import PrometheusClient

from .host_collection import collect_hosts
from .host_inventory import prepare, validate_schema
from .jobs import NodeExporterDataSource
from .metadata import MetadataError, load_bindings


class NodeExporterHostFactsDataSource(NodeExporterDataSource):
    class Meta:
        name = "node_exporter host facts to Nautobot (via Prometheus)"
        data_source = "Prometheus node_exporter host facts"
        is_singleton = True

    def sync_data(self, memory_profiling):
        if self.parallel_loading:
            raise MetadataError("parallel-loading-unsupported")
        validate_schema()
        loaded = load_bindings(self.integration.pk)
        with PrometheusClient(connection_from_integration(self.integration)) as client:
            outcomes = collect_hosts(
                client, loaded.bindings, timezone.now().timestamp()
            )
        self.inventory_plan = prepare(self.integration, outcomes, self)
        try:
            DataSource.sync_data(self, memory_profiling)
        finally:
            self._retain_held(self.inventory_plan.held)

    def load_target_adapter(self):
        self.target_adapter = self.inventory_plan.target_adapter
        self.target_adapter.get_or_create_metadatatype = validate_schema
