"""Opt-in native Job registration without startup database operations."""

from typing import ClassVar

from django.conf import settings
from nautobot.apps import NautobotAppConfig
from nautobot.extras.plugins.exceptions import PluginImproperlyConfigured


class PrometheusConfig(NautobotAppConfig):
    name = "nautobot_ssot_prometheus"
    verbose_name = "Prometheus SSoT"
    version = "0.1.0"
    description = "Native node_exporter inventory synchronization through Prometheus"
    default_settings: ClassVar[dict] = {
        "enable_node_exporter": False,
        "enable_node_exporter_host_facts": False,
    }

    @classmethod
    def validate(cls, user_config, nautobot_version):
        if set(user_config) - cls.default_settings.keys():
            raise PluginImproperlyConfigured("Unsupported Prometheus app setting.")
        for key in cls.default_settings:
            if type(user_config.get(key, False)) is not bool:
                raise PluginImproperlyConfigured(f"{key} must be a boolean.")
        super().validate(user_config, nautobot_version)

    def ready(self):
        super().ready()
        from nautobot.apps.jobs import register_jobs

        config = settings.PLUGINS_CONFIG[self.name]
        jobs = []
        if config["enable_node_exporter"]:
            from .integrations.node_exporter.jobs import NodeExporterDataSource

            jobs.append(NodeExporterDataSource)
        if config["enable_node_exporter_host_facts"]:
            from .integrations.node_exporter.host_jobs import (
                NodeExporterHostFactsDataSource,
            )

            jobs.append(NodeExporterHostFactsDataSource)
        if jobs:
            register_jobs(*jobs)
            self.features["jobs"] = jobs
