"""Native SSoT app with Django-independent collection imports."""


def __getattr__(name):
    # Nautobot explicitly requests config; collection users never load Django.
    if name == "config":
        from .apps import PrometheusConfig

        return PrometheusConfig
    raise AttributeError(name)
