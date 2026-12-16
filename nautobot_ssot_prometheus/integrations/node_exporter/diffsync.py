"""Native DiffSync models: each operation owns its short database transaction."""

from diffsync import Adapter, DiffSyncModel
from diffsync.exceptions import ObjectNotCreated, ObjectNotDeleted, ObjectNotUpdated
from django.apps import apps
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import DatabaseError, transaction
from nautobot.dcim.models import Device, Interface
from nautobot.extras.models import ObjectMetadata, Status
from nautobot.extras.signals import change_context_state
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Namespace
from nautobot_ssot.contrib import NautobotAdapter, NautobotModel

from . import lifecycle, metadata, shared_addresses


def _marker(obj):
    context = change_context_state.get()
    if context is None:
        raise metadata.MetadataError("missing-job-change-context")
    return lifecycle.status_marker(obj, context.change_id)


def _status(obj, name):
    from django.contrib.contenttypes.models import ContentType

    return Status.objects.get(
        name=name, content_types=ContentType.objects.get_for_model(obj)
    )


def _own(obj, plan, device_id):
    metadata.write(
        obj,
        metadata.OWNERSHIP,
        plan.integration_id,
        {
            "schema_version": 1,
            "integration_id": plan.integration_id,
            "device_id": device_id,
            "created_by_job_id": str(plan.job.job_result.pk),
            "lifecycle_change_id": _marker(obj),
        },
        plan.types,
    )
    plan.initial_coverage(obj, device_id)


def _update(obj, attrs, plan, device_id):
    owner = metadata.ownership(obj, plan.integration_id, device_id)
    status_changed = "status" in attrs and obj.status.name != attrs["status"]
    if status_changed:
        if attrs["status"] != "Active":
            if isinstance(obj, IPAddress):
                if not shared_addresses.absence(plan, obj, recheck=True):
                    raise metadata.MetadataError("absence-unconfirmed")
            else:
                plan.check_checkpoint(device_id)
        lifecycle.lifecycle_allowed(obj, owner)
        if (
            isinstance(obj, IPAddress)
            and attrs["status"] == "Deprecated"
            and obj.interface_assignments.exists()
        ):
            raise metadata.MetadataError("address-still-assigned")
    changed = False
    for field, value in attrs.items():
        if field == "status":
            value = _status(obj, value)
        if getattr(obj, field) != value:
            setattr(obj, field, value)
            changed = True
    if changed:
        obj.validated_save()
    if status_changed:
        value = {**owner.value, "lifecycle_change_id": _marker(obj)}
        metadata.write(obj, metadata.OWNERSHIP, plan.integration_id, value, plan.types)


class GuardedModel(NautobotModel):
    """Translate ORM failures before DiffSync can log raw exception parameters."""

    @classmethod
    def create(cls, adapter, ids, attrs):
        failure = None
        try:
            with transaction.atomic():
                obj = cls.create_native(adapter.plan, ids, attrs)
        except (
            metadata.MetadataError,
            DatabaseError,
            ValidationError,
            ObjectDoesNotExist,
            ValueError,
        ) as error:
            failure = (
                error.code
                if isinstance(error, metadata.MetadataError)
                else "failed-write"
            )
        if failure:
            adapter.plan.failed_records.add(
                (cls.get_type(), cls.create_unique_id(**ids))
            )
            adapter.plan.hold(
                failure, model=cls._model._meta.label_lower, **cls.hold_identity(ids)
            )
            raise ObjectNotCreated(failure)
        instance = DiffSyncModel.create.__func__(cls, adapter, ids, attrs)
        instance.pk = obj.pk
        return instance

    def update(self, attrs):
        failure = None
        try:
            with transaction.atomic():
                self.update_native(self.adapter.plan, attrs)
        except (
            metadata.MetadataError,
            DatabaseError,
            ValidationError,
            ObjectDoesNotExist,
            ValueError,
        ) as error:
            failure = (
                error.code
                if isinstance(error, metadata.MetadataError)
                else "failed-write"
            )
        if failure:
            self.adapter.plan.failed_records.add(
                (self.get_type(), self.get_unique_id())
            )
            self.adapter.plan.hold(
                failure,
                model=self._model._meta.label_lower,
                **self.hold_identity(self.get_identifiers()),
            )
            raise ObjectNotUpdated(failure)
        return DiffSyncModel.update(self, attrs)

    def delete(self):
        raise ObjectNotDeleted("entity-deletion-forbidden")

    @classmethod
    def hold_identity(cls, ids):
        return {
            "device_id": ids.get("device_id"),
            "interface": ids.get("name"),
            "address": ids.get("host"),
        }


class NativeInterface(GuardedModel):
    _model = Interface
    _modelname = "interface"
    _identifiers = ("device_id", "name")
    _attributes = ("mac_address", "mtu", "status")

    device_id: str
    name: str
    mac_address: str | None = None
    mtu: int | None = None
    status: str = "Active"

    @classmethod
    def create_native(cls, plan, ids, attrs):
        Device.objects.select_for_update().get(pk=ids["device_id"])
        plan.check_binding(ids["device_id"])
        if Interface.objects.filter(**ids).exists():
            raise metadata.MetadataError("ownership-conflict")
        candidate = plan.interface_candidates[(ids["device_id"], ids["name"])]
        obj = Interface(**ids, type=candidate.type, status=_status(Interface, "Active"))
        for field in ("mac_address", "mtu"):
            if attrs.get(field) is not None:
                setattr(obj, field, attrs[field])
        obj.validated_save()
        _own(obj, plan, ids["device_id"])
        plan.interface_ids[(ids["device_id"], ids["name"])] = str(obj.pk)
        return obj

    def update_native(self, plan, attrs):
        Device.objects.select_for_update().get(pk=self.device_id)
        plan.check_binding(self.device_id)
        obj = Interface.objects.select_for_update().get(
            pk=self.pk, device_id=self.device_id, name=self.name
        )
        _update(obj, attrs, plan, self.device_id)


class NativeAddress(GuardedModel):
    _model = IPAddress
    _modelname = "ip_address"
    _identifiers = ("namespace_id", "host")
    _attributes = ("mask_length", "status")

    namespace_id: str
    host: str
    mask_length: int
    status: str = "Active"

    @classmethod
    def create_native(cls, plan, ids, attrs):
        device_id = plan.address_devices[(ids["namespace_id"], ids["host"])]
        key = (ids["namespace_id"], ids["host"])
        plan.lock_address_devices(key)
        Namespace.objects.select_for_update().get(pk=ids["namespace_id"])
        if IPAddress.objects.filter(
            parent__namespace_id=ids["namespace_id"], host=ids["host"]
        ).exists():
            raise metadata.MetadataError("ownership-conflict")
        # Interface creation may have failed earlier in this non-atomic sync.
        plan.verify_address_interface(*key)
        prefix = plan.find_prefix(ids["namespace_id"], ids["host"])
        if str(prefix.pk) != plan.address_parents[key]:
            raise metadata.MetadataError("ambiguous-prefix")
        obj = IPAddress(
            address=f"{ids['host']}/{attrs['mask_length']}",
            parent=prefix,
            status=_status(IPAddress, "Active"),
        )
        obj.validated_save()
        _own(obj, plan, device_id)
        plan.address_ids[key] = str(obj.pk)
        plan.address_owners[key] = dict(
            metadata.address_ownership(obj, plan.integration_id).value
        )
        return obj

    def update_native(self, plan, attrs):
        device_id = plan.address_devices[(self.namespace_id, self.host)]
        key = (self.namespace_id, self.host)
        plan.lock_address_devices(key)
        Namespace.objects.select_for_update().get(pk=self.namespace_id)
        obj = IPAddress.objects.select_for_update().get(
            pk=self.pk, parent__namespace_id=self.namespace_id, host=self.host
        )
        plan.check_address(obj, key)
        if plan.find_prefix(*key).pk != obj.parent_id:
            raise metadata.MetadataError("ambiguous-prefix")
        if plan.address_interfaces.get(key):
            plan.verify_address_interface(*key)
        _update(obj, attrs, plan, device_id)


class NativeAssignment(GuardedModel):
    _model = IPAddressToInterface
    _modelname = "assignment"
    _identifiers = ("device_id", "name", "namespace_id", "host")
    _attributes = ()

    device_id: str
    name: str
    namespace_id: str
    host: str

    @classmethod
    def endpoints(cls, plan, ids):
        for model, identity in (
            (NativeInterface, {"device_id": ids["device_id"], "name": ids["name"]}),
            (NativeAddress, {"namespace_id": ids["namespace_id"], "host": ids["host"]}),
        ):
            if (
                model.get_type(),
                model.create_unique_id(**identity),
            ) in plan.failed_records:
                raise metadata.MetadataError("endpoint-write-failed")
        key = (ids["namespace_id"], ids["host"])
        plan.lock_address_devices(key, extra=(ids["device_id"],))
        plan.check_binding(ids["device_id"])
        interface = Interface.objects.select_for_update().get(
            device_id=ids["device_id"], name=ids["name"]
        )
        address = IPAddress.objects.select_for_update().get(
            parent__namespace_id=ids["namespace_id"], host=ids["host"]
        )
        plan.check_interface(interface, ids["device_id"], ids["name"])
        plan.check_address(address, key)
        return interface, address

    @classmethod
    def create_native(cls, plan, ids, attrs):
        interface, address = cls.endpoints(plan, ids)
        planned_address = plan.source_adapter.get_or_none(
            NativeAddress,
            NativeAddress.create_unique_id(
                namespace_id=ids["namespace_id"], host=ids["host"]
            ),
        )
        # The endpoint lock is still held. Compare the desired mask, which may
        # have been applied earlier in this sync, only when adding a link.
        if (
            planned_address is None
            or address.mask_length != planned_address.mask_length
        ):
            raise metadata.MetadataError("ambiguous-address")
        if IPAddressToInterface.objects.filter(
            interface=interface, ip_address=address
        ).exists():
            raise metadata.MetadataError("assignment-ownership-conflict")
        provenance = metadata.assignment_map(interface, plan.integration_id)
        obj = IPAddressToInterface(interface=interface, ip_address=address)
        obj.validated_save()
        provenance[str(obj.pk)] = {
            "ip_address_id": str(address.pk),
            "created_by_job_id": str(plan.job.job_result.pk),
        }
        cls.save_provenance(plan, interface, provenance)
        return obj

    @staticmethod
    def save_provenance(plan, interface, assignments):
        metadata.write(
            interface,
            metadata.ASSIGNMENTS,
            plan.integration_id,
            {
                "schema_version": 1,
                "integration_id": plan.integration_id,
                "assignments": assignments,
            },
            plan.types,
        )

    def delete(self):
        failure = None
        plan = self.adapter.plan
        try:
            with transaction.atomic():
                if str(self.pk) not in plan.confirmed_links:
                    raise metadata.MetadataError("absence-unconfirmed")
                interface, address = self.endpoints(plan, self.get_identifiers())
                plan.check_checkpoint(self.device_id)
                provenance = metadata.assignment_map(interface, plan.integration_id)
                entry = provenance.get(str(self.pk))
                if entry is None or entry["ip_address_id"] != str(address.pk):
                    raise metadata.MetadataError("assignment-ownership-conflict")
                obj = IPAddressToInterface.objects.select_for_update().get(
                    pk=self.pk, interface=interface, ip_address=address
                )
                obj.delete()
                del provenance[str(self.pk)]
                self.save_provenance(plan, interface, provenance)
        except (
            metadata.MetadataError,
            DatabaseError,
            ValidationError,
            ObjectDoesNotExist,
        ) as error:
            failure = (
                error.code
                if isinstance(error, metadata.MetadataError)
                else "failed-write"
            )
        if failure:
            plan.hold(
                failure,
                model="ipam.ipaddresstointerface",
                device_id=self.device_id,
                interface=self.name,
                address=self.host,
            )
            raise ObjectNotDeleted(failure)
        return DiffSyncModel.delete(self)


class NativeCoverage(GuardedModel):
    _model = ObjectMetadata
    _modelname = "coverage"
    _identifiers = ("object_label", "object_id")
    _attributes = ("value",)

    object_label: str
    object_id: str
    value: dict

    @classmethod
    def create_native(cls, plan, ids, attrs):
        device_id = plan.coverage_devices[(ids["object_label"], ids["object_id"])]
        if ids["object_label"] == "ipam.ipaddress":
            address = IPAddress.objects.get(pk=ids["object_id"])
            key = (str(address.parent.namespace_id), str(address.host))
            plan.lock_address_devices(key)
            names, _ = shared_addresses.participants(plan, address)
            for participant in names:
                if participant in plan.bindings:
                    plan.check_binding(participant)
                elif (
                    metadata.read(
                        Device.objects.get(pk=participant),
                        metadata.BINDING,
                        plan.integration_id,
                    )
                    is not None
                    and participant not in plan.invalid_devices
                ):
                    raise metadata.MetadataError("binding-changed")
        else:
            Device.objects.select_for_update().get(pk=device_id)
        obj = (
            apps.get_model(ids["object_label"])
            .objects.select_for_update()
            .get(pk=ids["object_id"])
        )
        if isinstance(obj, IPAddress):
            plan.check_address(obj, key)
        elif not isinstance(obj, Device):
            plan.check_interface(obj, device_id, obj.name)
        # Recompute under the lock: a scope/coverage change since preview must
        # not let an older plan overwrite the newer checkpoint.
        if plan.coverage_value(obj, device_id) != attrs["value"]:
            raise metadata.MetadataError("coverage-changed")
        if device_id in plan.bindings:
            plan.check_binding(device_id)
        elif (
            metadata.read(
                Device.objects.get(pk=device_id), metadata.BINDING, plan.integration_id
            )
            is not None
            and device_id not in plan.invalid_devices
        ):
            raise metadata.MetadataError("binding-changed")
        return metadata.write(
            obj, metadata.COVERAGE, plan.integration_id, attrs["value"], plan.types
        )

    def update_native(self, plan, attrs):
        self.create_native(plan, self.get_identifiers(), attrs)


class SourceAdapter(Adapter):
    interface = NativeInterface
    ip_address = NativeAddress
    assignment = NativeAssignment
    coverage = NativeCoverage
    top_level = ("interface", "ip_address", "assignment", "coverage")


class InventoryAdapter(NautobotAdapter):
    interface = NativeInterface
    ip_address = NativeAddress
    assignment = NativeAssignment
    coverage = NativeCoverage
    top_level = SourceAdapter.top_level

    def __init__(self, *, plan):
        super().__init__(job=plan.job, sync=getattr(plan.job, "sync", None))
        self.plan = plan

    def load(self):
        """Snapshots are loaded explicitly by prepare to preserve held records."""
