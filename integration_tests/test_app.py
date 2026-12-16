"""Cold app registration, including collection-only import isolation."""

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase


class AppTests(SimpleTestCase):
    def test_unknown_integration_or_non_boolean_enablement_is_rejected(self):
        from nautobot.extras.plugins.exceptions import PluginImproperlyConfigured

        from nautobot_ssot_prometheus.apps import PrometheusConfig

        for config in (
            {"enable_unknown": True},
            {"enable_node_exporter": "false"},
            {"enable_node_exporter_host_facts": "false"},
        ):
            with (
                self.subTest(config=config),
                self.assertRaises(PluginImproperlyConfigured),
            ):
                PrometheusConfig.validate(config, "3.2.4")

    def test_collection_import_does_not_initialize_django(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; import nautobot_ssot_prometheus.integrations.node_exporter.collection; assert 'django' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cold_enabled_and_disabled_registration_without_database_access(self):
        self.assertIsNotNone(
            importlib.util.find_spec("nautobot_ssot_prometheus.apps"),
            "native app is not implemented",
        )
        script = """
import sys
sys.argv.append('test')
from nautobot.core.cli import load_settings
load_settings('integration_tests/nautobot_config.py')
from django.db.backends.utils import CursorWrapper
def reject_database(*args, **kwargs):
    raise AssertionError('Startup attempted database access')
CursorWrapper.execute = reject_database
CursorWrapper.executemany = reject_database
import django
django.setup()
from django.conf import settings
from nautobot.extras.jobs import get_jobs
from django.apps import apps
enabled = settings.PLUGINS_CONFIG['nautobot_ssot_prometheus']['enable_node_exporter']
key = 'nautobot_ssot_prometheus.integrations.node_exporter.jobs.NodeExporterDataSource'
assert (key in get_jobs()) == enabled
assert bool(apps.get_app_config('nautobot_ssot_prometheus').features.get('jobs')) == enabled
if not enabled:
    assert 'nautobot_ssot_prometheus.jobs' not in sys.modules
    assert 'nautobot_ssot_prometheus.integrations.node_exporter.jobs' not in sys.modules
"""
        for enabled in ("true", "false", "default"):
            with self.subTest(enabled=enabled):
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=Path(__file__).resolve().parents[1],
                    env={
                        **os.environ,
                        "NAUTOBOT_TEST_NODE_EXPORTER": enabled,
                        "NAUTOBOT_TEST_HOST_FACTS": "false",
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_host_registration_is_independent_opt_in_and_never_accesses_database(self):
        script = """
import sys
sys.argv.append('test')
from nautobot.core.cli import load_settings
load_settings('integration_tests/nautobot_config.py')
from django.db.backends.utils import CursorWrapper
def reject_database(*args, **kwargs):
    raise AssertionError('Startup attempted database access')
CursorWrapper.execute = reject_database
CursorWrapper.executemany = reject_database
import django
django.setup()
from django.conf import settings
from nautobot.extras.jobs import get_jobs
config = settings.PLUGINS_CONFIG['nautobot_ssot_prometheus']
assert ('nautobot_ssot_prometheus.integrations.node_exporter.jobs.NodeExporterDataSource' in get_jobs()) == config['enable_node_exporter']
assert ('nautobot_ssot_prometheus.integrations.node_exporter.host_jobs.NodeExporterHostFactsDataSource' in get_jobs()) == config['enable_node_exporter_host_facts']
"""
        for host, network in (
            ("true", "false"),
            ("false", "true"),
            ("true", "true"),
            ("default", "default"),
        ):
            with self.subTest(host=host, network=network):
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    cwd=Path(__file__).resolve().parents[1],
                    env={
                        **os.environ,
                        "NAUTOBOT_TEST_HOST_FACTS": host,
                        "NAUTOBOT_TEST_NODE_EXPORTER": network,
                    },
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
