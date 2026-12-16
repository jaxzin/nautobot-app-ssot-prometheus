"""Read-only schema preflight and conservative native metadata authority."""

import re
from dataclasses import dataclass
from uuid import UUID

from django.contrib.contenttypes.models import ContentType
from nautobot.dcim.models import Device, Interface
from nautobot.extras.models import (
    ExternalIntegration,
    JobResult,
    MetadataType,
    ObjectMetadata,
)
from nautobot.ipam.models import IPAddress, Namespace

from .bindings import Binding, BindingError

BINDING = "node_exporter binding"
OWNERSHIP = "node_exporter ownership"
ASSIGNMENTS = "node_exporter assignment ownership"
COVERAGE = "node_exporter coverage"
SCHEMA = {
    BINDING: (Device,),
    OWNERSHIP: (Interface, IPAddress),
    ASSIGNMENTS: (Interface,),
    COVERAGE: (Device, Interface, IPAddress),
}


class MetadataError(ValueError):
    """Safe connector reason; never contains a metadata payload."""

    def __init__(self, code="invalid-metadata"):
        self.code = code
        super().__init__(code)


def validate_schema() -> dict[str, MetadataType]:
    """Validate pre-provisioned JSON definitions without repairing any schema."""
    types = {item.name: item for item in MetadataType.objects.filter(name__in=SCHEMA)}
    if types.keys() != SCHEMA.keys():
        raise MetadataError("missing-metadata-schema")
    for name, models in SCHEMA.items():
        expected = {ContentType.objects.get_for_model(model).pk for model in models}
        actual = set(types[name].content_types.values_list("pk", flat=True))
        if types[name].data_type != "json" or actual != expected:
            raise MetadataError("invalid-metadata-schema")
    return types


def uuid_string(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise MetadataError("invalid-metadata-reference") from None


def held_entry(
    reason, *, device_id=None, obj=None, interface=None, address=None, model="binding"
):
    return {
        "device_id": str(device_id) if device_id else None,
        "model": obj._meta.label_lower if obj is not None else model,
        "object_id": str(obj.pk) if obj is not None else None,
        "interface": interface,
        "address": address,
        "reason": reason,
        "prerequisite": None,
        "remediation": "Review the binding, source evidence, and native record prerequisites.",
    }


@dataclass(frozen=True)
class BindingLoad:
    bindings: tuple[Binding, ...]
    held: tuple[dict, ...]


def load_bindings(integration_id) -> BindingLoad:
    """Keep independent valid bindings when a different metadata row is invalid."""
    types = validate_schema()
    integration_id = uuid_string(integration_id)
    if not ExternalIntegration.objects.filter(pk=integration_id).exists():
        raise MetadataError("missing-integration")
    bindings, held, seen = [], [], set()
    rows = ObjectMetadata.objects.filter(metadata_type=types[BINDING]).select_related(
        "assigned_object_type"
    )
    for row in rows:
        value = row.value
        if isinstance(value, dict) and value.get("integration_id") != integration_id:
            # A malformed integration reference cannot safely be attributed.
            try:
                uuid_string(value.get("integration_id"))
            except MetadataError:
                held.append(
                    held_entry("invalid-binding", device_id=row.assigned_object_id)
                )
            continue
        try:
            if (
                row.scoped_fields
                or row.assigned_object_type.model_class() is not Device
            ):
                raise MetadataError("invalid-binding")
            binding = Binding.from_dict(str(row.assigned_object_id), value)
            namespaces = {binding.namespace_id} | {
                rule.namespace_id for rule in binding.address_scopes or ()
            }
            namespaces_exist = Namespace.objects.filter(
                pk__in=namespaces
            ).count() == len(namespaces)
            if (
                not Device.objects.filter(pk=binding.device_id).exists()
                or not namespaces_exist
            ):
                raise MetadataError("missing-binding-reference")
            if binding.device_id in seen:
                bindings = [
                    item for item in bindings if item.device_id != binding.device_id
                ]
                raise MetadataError("duplicate-device-binding")
            seen.add(binding.device_id)
            bindings.append(binding)
        except (MetadataError, BindingError) as error:
            held.append(held_entry(error.code, device_id=row.assigned_object_id))
    invalid_devices = {entry["device_id"] for entry in held}
    return BindingLoad(
        tuple(item for item in bindings if item.device_id not in invalid_devices),
        tuple(held),
    )


def rows_for(obj, name):
    return ObjectMetadata.objects.filter(
        assigned_object_type=ContentType.objects.get_for_model(obj),
        assigned_object_id=obj.pk,
        metadata_type__name=name,
    ).select_related("metadata_type")


def read(obj, name, integration_id):
    """Select exactly one unscoped record for this source; never guess duplicates."""
    matches = []
    for row in rows_for(obj, name):
        value = row.value
        if not isinstance(value, dict):
            raise MetadataError()
        uuid_string(value.get("integration_id"))
        if value.get("integration_id") == str(integration_id):
            if row.scoped_fields:
                raise MetadataError()
            matches.append(row)
    if len(matches) > 1:
        raise MetadataError("duplicate-metadata")
    return matches[0] if matches else None


def foreign_evidence(obj):
    if hasattr(obj, "tags") and obj.tags.filter(name="unifi-ssot").exists():
        return True
    return obj.associated_object_metadata.filter(
        metadata_type__name__istartswith="tailscale"
    ).exists()


def ownership(obj, integration_id, device_id):
    """Only a single validated creator marker grants authority."""
    if isinstance(obj, Interface) and str(obj.device_id) != str(device_id):
        raise MetadataError("ownership-conflict")
    rows = list(rows_for(obj, OWNERSHIP))
    if foreign_evidence(obj) or len(rows) != 1:
        raise MetadataError("ownership-conflict")
    (row,) = rows
    value = row.value
    keys = {
        "schema_version",
        "integration_id",
        "device_id",
        "created_by_job_id",
        "lifecycle_change_id",
    }
    if (
        row.scoped_fields
        or not isinstance(value, dict)
        or value.keys() != keys
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
    ):
        raise MetadataError("ownership-conflict")
    if uuid_string(value["integration_id"]) != str(integration_id) or uuid_string(
        value["device_id"]
    ) != str(device_id):
        raise MetadataError("ownership-conflict")
    if (
        not Device.objects.filter(pk=device_id).exists()
        or not JobResult.objects.filter(
            pk=uuid_string(value["created_by_job_id"])
        ).exists()
    ):
        raise MetadataError("invalid-metadata-reference")
    if value["lifecycle_change_id"] is not None:
        uuid_string(value["lifecycle_change_id"])
    return row


def address_ownership(obj, integration_id):
    """Validate an IP's immutable creator independently of observing Devices."""
    row = read(obj, OWNERSHIP, integration_id)
    if row is None:
        raise MetadataError("ownership-conflict")
    creator = uuid_string(row.value.get("device_id"))
    return ownership(obj, integration_id, creator)


def write(obj, name, integration_id, value, types):
    """Caller locks the parent object and provides the short atomic boundary."""
    row = read(obj, name, integration_id)
    if row is not None and row.value == value:
        return row
    if row is None:
        # Native [] field scope covers the whole object, so another source's
        # same-type row cannot coexist. Preserve it and report this prerequisite.
        if rows_for(obj, name).exists():
            raise MetadataError("metadata-source-conflict")
        row = ObjectMetadata(
            metadata_type=types[name], assigned_object=obj, scoped_fields=[]
        )
    row.value = value
    row.validated_save()
    return row


def assignment_map(interface, integration_id):
    row = read(interface, ASSIGNMENTS, integration_id)
    if row is None:
        return {}
    value = row.value
    if (
        value.keys() != {"schema_version", "integration_id", "assignments"}
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or not isinstance(value["assignments"], dict)
    ):
        raise MetadataError("invalid-assignment-ownership")
    for link_id, entry in value["assignments"].items():
        uuid_string(link_id)
        if not isinstance(entry, dict) or entry.keys() != {
            "ip_address_id",
            "created_by_job_id",
        }:
            raise MetadataError("invalid-assignment-ownership")
        if (
            not IPAddress.objects.filter(
                pk=uuid_string(entry["ip_address_id"])
            ).exists()
            or not JobResult.objects.filter(
                pk=uuid_string(entry["created_by_job_id"])
            ).exists()
        ):
            raise MetadataError("invalid-metadata-reference")
    return dict(value["assignments"])


def validate_coverage(obj, value):
    """Only native references and connector-defined conditions enter a diff."""
    keys = {
        "schema_version",
        "integration_id",
        "coverage",
        "reason",
        "job_result_id",
        "job_url",
    }
    if isinstance(obj, Device):
        keys |= {"scope_revision", "eligible_since"}
    if (
        not isinstance(value, dict)
        or value.keys() != keys
        or type(value["schema_version"]) is not int
        or value["schema_version"] != 1
        or any(
            not isinstance(value[field], str)
            for field in (
                "integration_id",
                "coverage",
                "reason",
                "job_result_id",
                "job_url",
            )
        )
    ):
        raise MetadataError("invalid-coverage-checkpoint")
    if value["coverage"] not in ("covered", "outside-scope", "unknown") or value[
        "reason"
    ] not in {
        "eligible-collection",
        "invalid-binding",
        "no-current-device-binding",
        "interface-excluded",
        "unmatched-interface-selection",
        "namespace-outside-scope",
        "address-outside-scope",
        "collection-incomplete",
        "unmatched-address-scope",
        "ambiguous-address-scope",
        "missing-address-scope-interface",
    }:
        raise MetadataError("invalid-coverage-checkpoint")
    if not ExternalIntegration.objects.filter(
        pk=uuid_string(value["integration_id"])
    ).exists():
        raise MetadataError("invalid-metadata-reference")
    result = JobResult.objects.filter(pk=uuid_string(value["job_result_id"])).first()
    if result is None or value["job_url"] != result.get_absolute_url():
        raise MetadataError("invalid-metadata-reference")
    if isinstance(obj, Device):
        revision = value["scope_revision"]
        if revision is not None and (
            not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{64}", revision)
        ):
            raise MetadataError("invalid-coverage-checkpoint")
        if value["eligible_since"] is not None:
            from .lifecycle import timestamp

            timestamp(value["eligible_since"])
            if revision is None or value["coverage"] != "covered":
                raise MetadataError("invalid-coverage-checkpoint")
