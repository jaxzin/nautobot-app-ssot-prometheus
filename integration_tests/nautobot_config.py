"""Disposable loopback-only test configuration, never production settings."""

import os
import secrets
import sys

from nautobot.core.settings import *

if "test" not in sys.argv:
    raise RuntimeError("Native test configuration requires the test command.")

SECRET_KEY = secrets.token_urlsafe(50)
ALLOWED_HOSTS = ["testserver", "localhost", "127.0.0.1"]
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "HOST": "127.0.0.1",
        "PORT": int(os.environ["NAUTOBOT_TEST_POSTGRES_PORT"]),
        "NAME": "prometheus_native_test",
        "USER": "nautobot_test",
        "PASSWORD": "",
    }
}
_redis = "redis://127.0.0.1:" + os.environ["NAUTOBOT_TEST_REDIS_PORT"]
CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": _redis + "/1",
        "OPTIONS": {"CLIENT_CLASS": "django_redis.client.DefaultClient"},
    }
}
CELERY_BROKER_URL = _redis + "/0"
PLUGINS = ["nautobot_ssot", "nautobot_ssot_prometheus"]
_enable_node_exporter = os.environ.get("NAUTOBOT_TEST_NODE_EXPORTER", "true")
_enable_host_facts = os.environ.get("NAUTOBOT_TEST_HOST_FACTS", "true")
PLUGINS_CONFIG = {
    "nautobot_ssot": {},
    "nautobot_ssot_prometheus": (
        {}
        if _enable_node_exporter == "default"
        else {"enable_node_exporter": _enable_node_exporter == "true"}
    ),
}
if _enable_host_facts != "default":
    PLUGINS_CONFIG["nautobot_ssot_prometheus"]["enable_node_exporter_host_facts"] = (
        _enable_host_facts == "true"
    )
INSTALLATION_METRICS_ENABLED = False
METRICS_ENABLED = False
OTEL_PYTHON_DJANGO_INSTRUMENT = False
TEST_RUNNER = "django.test.runner.DiscoverRunner"
TEST_USE_FACTORIES = False
