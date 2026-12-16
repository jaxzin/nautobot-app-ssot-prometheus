"""Disposable native records and synthetic Prometheus evidence for local tests."""

import logging
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from nautobot.dcim.models import (
    Device,
    DeviceType,
    Interface,
    Location,
    LocationType,
    Manufacturer,
)
from nautobot.extras.models import (
    ExternalIntegration,
    JobResult,
    MetadataType,
    ObjectMetadata,
    Role,
    Status,
)
from nautobot.ipam.models import IPAddress, Namespace, Prefix

from nautobot_ssot_prometheus.integrations.node_exporter.bindings import Binding, Target
from nautobot_ssot_prometheus.integrations.node_exporter.collection import (
    CollectedBinding,
)
from nautobot_ssot_prometheus.integrations.node_exporter.projection import (
    AddressCandidate,
    InterfaceCandidate,
    Projection,
)


def provision_schema():
    for name, models in {
        "node_exporter binding": [Device],
        "node_exporter ownership": [Interface, IPAddress],
        "node_exporter assignment ownership": [Interface],
        "node_exporter coverage": [Device, Interface, IPAddress],
    }.items():
        item = MetadataType.objects.create(name=name, data_type="json")
        item.content_types.set(
            ContentType.objects.get_for_model(model) for model in models
        )


def put_metadata(obj, name, value):
    row = ObjectMetadata(
        metadata_type=MetadataType.objects.get(name=name),
        assigned_object=obj,
        scoped_fields=[],
    )
    row.value = value
    row.validated_save()
    return row


def native_fixture():
    provision_schema()
    active = Status.objects.get(name="Active")
    role = Role.objects.create(name="test-server")
    role.content_types.add(ContentType.objects.get_for_model(Device))
    maker = Manufacturer.objects.create(name="test-maker")
    dtype = DeviceType.objects.create(manufacturer=maker, model="test-host")
    ltype = LocationType.objects.create(name="test-site")
    ltype.content_types.add(ContentType.objects.get_for_model(Device))
    location = Location.objects.create(
        name="test-site", location_type=ltype, status=active
    )
    device = Device.objects.create(
        name="test-device",
        device_type=dtype,
        role=role,
        location=location,
        status=active,
    )
    namespace = Namespace.objects.create(name="test-routing")
    prefix = Prefix.objects.create(
        prefix="192.0.2.0/24", namespace=namespace, status=active
    )
    integration = ExternalIntegration.objects.create(
        name="test-prometheus",
        remote_url="http://prometheus.invalid",
        extra_config={"auth_type": "none"},
    )
    user = get_user_model().objects.create_user(username="test-importer")
    result = JobResult.objects.create(name="test-node-exporter", user=user)
    job = SimpleNamespace(
        job_result=result,
        logger=logging.getLogger("native-test"),
        evaluation_time=10000.0,
    )
    value = {
        "integration_id": str(integration.pk),
        "namespace_id": str(namespace.pk),
        "target_labels": {"job": "node", "instance": "test-target"},
        "interface_include": ["eth*"],
        "interface_exclude": [],
    }
    binding_row = put_metadata(device, "node_exporter binding", value)
    binding = Binding.from_dict(str(device.pk), value)
    target = Target(value["target_labels"], 30)
    projection = Projection(
        (InterfaceCandidate("eth0", "other", "02:00:00:00:00:01", 1500),),
        (AddressCandidate("eth0", "192.0.2.10", 24),),
        (),
        True,
        True,
    )
    outcome = CollectedBinding(binding, target, projection)
    return SimpleNamespace(**locals())


class RawHistory:
    """Only the source transport boundary is replaced; all destination work is native."""

    def __init__(self, now, fail=False):
        self.now, self.fail, self.queries = now, fail, []

    def query(self, expression, at):
        from nautobot_ssot_prometheus.transport import PrometheusError

        self.queries.append(expression)
        if self.fail:
            raise PrometheusError("query_warnings")
        metric = expression.split("{", 1)[0]
        times = list(range(int(self.now) - 3660, int(self.now) + 1, 30))
        labels = {"job": "node", "instance": "test-target", "__name__": metric}

        def row(extra):
            return {"metric": {**labels, **extra}, "values": [[t, "1"] for t in times]}

        rows = {
            "up": [row({})],
            "node_scrape_collector_success": [
                row({"collector": "netclass"}),
                row({"collector": "netdev"}),
            ],
            "node_network_info": [row({"device": "lo"})],
            "node_network_address_info": [],
        }
        return {"resultType": "matrix", "result": rows[metric]}


class EnumeratedHistory(RawHistory):
    """Synthetic HTTP boundary with independently timed or incomplete channels."""

    def __init__(
        self, now, *, missing_at=None, enumeration_offset=0, enumeration_gap=None
    ):
        super().__init__(now)
        self.missing_at = missing_at
        self.enumeration_offset = enumeration_offset
        self.enumeration_gap = enumeration_gap

    def query(self, expression, at):
        result = super().query(expression, at)
        if expression.startswith("node_network_info{"):
            for row in result["result"]:
                row["values"] = [
                    [time + self.enumeration_offset, value]
                    for time, value in row["values"]
                    if time != self.missing_at
                    and time + self.enumeration_offset <= at
                    and not (
                        self.enumeration_gap is not None
                        and self.enumeration_gap[0] < time <= self.enumeration_gap[1]
                    )
                ]
        return result
