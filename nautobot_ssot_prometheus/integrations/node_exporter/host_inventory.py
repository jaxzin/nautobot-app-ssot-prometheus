"""Six source-owned Device facts through native SSoT and per-host transactions."""

from diffsync import Adapter
from django.contrib.contenttypes.models import ContentType
from nautobot.dcim.models import Device, Platform, SoftwareVersion
from nautobot.extras.models import CustomField, JobResult, MetadataType, ObjectMetadata
from nautobot_ssot.contrib import NautobotAdapter

from . import metadata
from .bindings import Binding, BindingError
from .diffsync import GuardedModel, _status

OWNER = "node_exporter host facts ownership"
CUSTOM_FIELDS = {
    "host_cpu_threads": "integer",
    "host_memory_usable_bytes": "integer",
    "host_architecture": "text",
    "host_kernel_release": "text",
}
FIELDS = (
    "platform",
    "software_version",
    *(f"custom_fields.{key}" for key in CUSTOM_FIELDS),
)


def validate_schema():
    """Desired schema is installed by deployment, never repaired by a Job."""
    device_type = ContentType.objects.get_for_model(Device)
    owner = MetadataType.objects.filter(name=OWNER).first()
    if (
        owner is None
        or owner.data_type != "json"
        or set(owner.content_types.values_list("pk", flat=True)) != {device_type.pk}
    ):
        raise metadata.MetadataError("invalid-host-facts-schema")
    fields = {
        field.key: field for field in CustomField.objects.filter(key__in=CUSTOM_FIELDS)
    }
    if fields.keys() != CUSTOM_FIELDS.keys() or any(
        fields[key].type != kind
        or set(fields[key].content_types.values_list("pk", flat=True))
        != {device_type.pk}
        for key, kind in CUSTOM_FIELDS.items()
    ):
        raise metadata.MetadataError("invalid-host-facts-schema")
    return owner


def _values(device):
    return {
        "platform": device.platform.name if device.platform_id else None,
        "software_version": (
            device.software_version.platform.name,
            device.software_version.version,
        )
        if device.software_version_id
        else None,
        **{key: device.cf.get(key) for key in CUSTOM_FIELDS},
    }


def _authority(device, binding):
    rows = list(metadata.rows_for(device, OWNER))
    conflict = metadata.MetadataError("host-facts-ownership-conflict")
    # A field-scoped claim is distinct from ownership of Device identity.
    for row in device.associated_object_metadata.exclude(metadata_type__name=OWNER):
        scoped = set(row.scoped_fields or ())
        paths = []
        if isinstance(row.value, dict):
            for key in ("field_paths", "own_update_paths"):
                candidate = row.value.get(key, [])
                if isinstance(candidate, list):
                    paths.extend(candidate)
        if scoped.intersection(
            {"platform", "software_version", "_custom_field_data", *CUSTOM_FIELDS}
        ) or any(path in FIELDS for path in paths):
            raise conflict
    if not rows:
        if any(value is not None for value in _values(device).values()):
            raise conflict
        return None
    if len(rows) != 1:
        raise conflict
    row = rows[0]
    value = row.value
    if (
        row.scoped_fields
        or not isinstance(value, dict)
        or set(value)
        != {
            "schema_version",
            "integration_id",
            "target_labels",
            "job_result_id",
            "field_paths",
        }
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or value["integration_id"] != binding.integration_id
        or value["target_labels"] != dict(binding.target_labels)
        or value["field_paths"] != list(FIELDS)
    ):
        raise conflict
    try:
        result_id = metadata.uuid_string(value["job_result_id"])
    except metadata.MetadataError:
        raise conflict from None
    if not JobResult.objects.filter(pk=result_id).exists():
        raise conflict
    return row


class NativeHostFacts(GuardedModel):
    _model = Device
    _modelname = "host_facts"
    _identifiers = ("device_id",)
    _attributes = ("platform", "software_version", *CUSTOM_FIELDS)

    device_id: str
    platform: str | None = None
    software_version: tuple[str, str] | None = None
    host_cpu_threads: int | None = None
    host_memory_usable_bytes: int | None = None
    host_architecture: str | None = None
    host_kernel_release: str | None = None

    @classmethod
    def create_native(cls, plan, ids, attrs):
        raise metadata.MetadataError("host-creation-forbidden")

    def update_native(self, plan, attrs):
        device = Device.objects.select_for_update().get(pk=self.pk)
        # Native metadata edits do not lock the GenericForeignKey parent.
        # Lock existing rows before rereading binding or field authority.
        list(device.associated_object_metadata.select_for_update(of=("self",)))
        binding = plan.bindings[self.device_id]
        current = metadata.read(device, metadata.BINDING, plan.integration_id)
        try:
            rebound = (
                Binding.from_dict(self.device_id, current.value) if current else None
            )
        except BindingError:
            rebound = None
        if rebound != binding:
            raise metadata.MetadataError("binding-changed")
        owner_type = validate_schema()
        owner = _authority(device, binding)
        facts = plan.facts[self.device_id]
        platform = Platform.objects.filter(name=facts.os_name).first()
        if platform is None:
            platform = Platform(name=facts.os_name)
            platform.validated_save()
        version = SoftwareVersion.objects.filter(
            platform=platform, version=facts.os_version
        ).first()
        if version is None:
            version = SoftwareVersion(
                platform=platform,
                version=facts.os_version,
                status=_status(SoftwareVersion, "Active"),
            )
            version.validated_save()
        device.platform = platform
        device.software_version = version
        for key in CUSTOM_FIELDS:
            setattr_value = getattr(facts, key.removeprefix("host_"))
            device.cf[key] = setattr_value
        device.validated_save()
        value = {
            "schema_version": 1,
            "integration_id": plan.integration_id,
            "target_labels": dict(binding.target_labels),
            "job_result_id": str(plan.job.job_result.pk),
            "field_paths": list(FIELDS),
        }
        if owner is None:
            owner = ObjectMetadata(
                metadata_type=owner_type,
                assigned_object=device,
                scoped_fields=[],
                value=value,
            )
        else:
            owner.value = value
        owner.validated_save()


class HostSourceAdapter(Adapter):
    host_facts = NativeHostFacts
    top_level = ("host_facts",)


class HostInventoryAdapter(NautobotAdapter):
    host_facts = NativeHostFacts
    top_level = ("host_facts",)


class HostInventoryPlan:
    def __init__(self, integration, outcomes, job):
        validate_schema()
        loaded = metadata.load_bindings(integration.pk)
        self.integration_id = str(integration.pk)
        self.job = job
        self.bindings = {binding.device_id: binding for binding in loaded.bindings}
        self.facts = {}
        self.held = list(loaded.held)
        self.failed_records = set()
        self.source_adapter = HostSourceAdapter()
        self.target_adapter = HostInventoryAdapter(job=job)
        self.source_adapter.plan = self.target_adapter.plan = self
        seen = set()
        for outcome in outcomes:
            device_id = outcome.binding.device_id
            if device_id in seen:
                raise metadata.MetadataError("duplicate-device-binding")
            seen.add(device_id)
            binding = self.bindings.get(device_id)
            if binding is None or binding != outcome.binding:
                self.hold("binding-changed", device_id=device_id, model="dcim.device")
                continue
            if outcome.facts is None or outcome.held:
                for item in outcome.held:
                    self.hold(item.reason, device_id=device_id, model="dcim.device")
                if not outcome.held:
                    self.hold(
                        "host-collection-failed",
                        device_id=device_id,
                        model="dcim.device",
                    )
                continue
            device = Device.objects.select_related("platform", "software_version").get(
                pk=device_id
            )
            try:
                _authority(device, binding)
            except metadata.MetadataError as error:
                self.hold(error.code, device_id=device_id, obj=device)
                continue
            self.facts[device_id] = facts = outcome.facts
            self.target_adapter.add(
                NativeHostFacts(device_id=device_id, pk=device.pk, **_values(device))
            )
            self.source_adapter.add(
                NativeHostFacts(
                    device_id=device_id,
                    platform=facts.os_name,
                    software_version=(facts.os_name, facts.os_version),
                    **{
                        key: getattr(facts, key.removeprefix("host_"))
                        for key in CUSTOM_FIELDS
                    },
                )
            )

    def hold(self, reason, **identity):
        self.held.append(metadata.held_entry(reason, **identity))


def prepare(integration, outcomes, job):
    return HostInventoryPlan(integration, outcomes, job)
