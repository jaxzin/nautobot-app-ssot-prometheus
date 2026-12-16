"""Reconstruct IP participants from native membership and assignment provenance.

This is a read-time view, never a participant ledger. Incomplete history can
describe uncertainty but cannot authorize absence.
"""

from collections import defaultdict
from ipaddress import ip_address

from django.contrib.contenttypes.models import ContentType
from nautobot.dcim.models import Interface
from nautobot.extras.models import ObjectChange, ObjectMetadata

from . import lifecycle, metadata
from .bindings import _address_in_scope


def _load_assignment_history(plan):
    """Map each IP id to interfaces whose assignment provenance ever named it.

    One bulk history query replaces a per-address, per-row scan.
    """
    rows = list(
        ObjectMetadata.objects.filter(
            metadata_type=plan.types[metadata.ASSIGNMENTS],
            assigned_object_type__model="interface",
            _value__integration_id=plan.integration_id,
        )
    )
    interface_by_row = {row.pk: str(row.assigned_object_id) for row in rows}
    history = defaultdict(set)
    for change in ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(ObjectMetadata),
        changed_object_id__in=list(interface_by_row),
    ):
        data = change.object_data_v2
        value = data.get("value") if isinstance(data, dict) else None
        assignments = value.get("assignments") if isinstance(value, dict) else None
        if not isinstance(assignments, dict):
            continue
        pk = interface_by_row[change.changed_object_id]
        for entry in assignments.values():
            if isinstance(entry, dict) and isinstance(entry.get("ip_address_id"), str):
                history[entry["ip_address_id"]].add(pk)
    return history


def _assignment_history(plan):
    # A plan caches this only while it is read-only (see InventoryPlan.build);
    # during apply, provenance changes, so each call reads current history.
    cached = getattr(plan, "assignment_history", None)
    return cached if cached is not None else _load_assignment_history(plan)


def participants(plan, address):
    """Return Device/interface participation and whether native history proves it."""
    names = defaultdict(set)
    creator = metadata.address_ownership(address, plan.integration_id).value[
        "device_id"
    ]
    names[creator]
    key = (str(address.parent.namespace_id), str(address.host))
    for device_id, name in plan.address_interfaces.get(key, ()):
        names[device_id].add(name)

    interfaces, removed, previous = {}, {}, set()
    complete = True
    changes = list(lifecycle.changes(address).order_by("time", "pk"))
    if not changes or changes[0].action != "create":
        complete = False
    for change in changes:
        data = change.object_data_v2
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("interfaces"), list)
            or data.get("vm_interfaces") != []
            or str(change.object_data.get("parent")) != str(address.parent_id)
        ):
            complete = False
            continue
        current = set()
        for item in data["interfaces"]:
            try:
                if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                    raise metadata.MetadataError()
                pk = metadata.uuid_string(item.get("id"))
                interface = Interface.objects.filter(pk=pk, name=item["name"]).first()
                if interface is None or pk in current:
                    raise metadata.MetadataError()
                interfaces[pk] = interface
                names[str(interface.device_id)].add(interface.name)
                current.add(pk)
            except metadata.MetadataError:
                complete = False
        for pk in previous - current:
            removed[pk] = change
        for pk in current:
            removed.pop(pk, None)
        previous = current

    links = list(address.interface_assignments.select_related("interface"))
    live = {str(link.interface_id) for link in links if link.interface_id is not None}
    if live != previous or any(link.interface_id is None for link in links):
        complete = False
    for link in links:
        if link.interface_id is None:
            continue
        interface = link.interface
        pk = str(interface.pk)
        interfaces[pk] = interface
        names[str(interface.device_id)].add(interface.name)
        try:
            provenance = metadata.assignment_map(interface, plan.integration_id)
            if provenance.get(str(link.pk), {}).get("ip_address_id") != str(address.pk):
                raise metadata.MetadataError("assignment-ownership-conflict")
        except metadata.MetadataError:
            complete = False

    # Corroborate membership with independent native provenance history. An IP
    # snapshot pruned between create and final unlink cannot erase a participant.
    for pk in sorted(_assignment_history(plan).get(str(address.pk), ())):
        interface = Interface.objects.filter(pk=pk).first()
        if interface is None:
            complete = False
            continue
        names[str(interface.device_id)].add(interface.name)
        if pk not in interfaces:
            complete = False
        interfaces[pk] = interface

    for pk, interface in interfaces.items():
        device_id = str(interface.device_id)
        try:
            metadata.ownership(interface, plan.integration_id, device_id)
            metadata.assignment_map(interface, plan.integration_id)
            if pk not in live:
                detached = removed.get(pk)
                binding = plan.bindings.get(device_id)
                if (
                    detached is None
                    or detached.change_context != "job"
                    or detached.action != "update"
                    or binding is None
                    or not plan._same_detached_checkpoint(binding, detached)
                    or not plan._owned_unlink(interface, address, detached)
                ):
                    complete = False
        except metadata.MetadataError:
            complete = False
    return names, complete


def coverage(plan, address):
    """Aggregate uncertainty without letting it veto a current positive fact."""
    names, complete = participants(plan, address)
    # This policy excludes the host regardless of who has ever participated.
    # Interface, binding and Namespace exclusions require complete participation.
    if not _address_in_scope(ip_address(str(address.host))):
        return ("outside-scope", "address-outside-scope"), names
    conditions = []
    for device_id, interface_names in names.items():
        binding = plan.bindings.get(device_id)
        outcome = plan.by_device.get(device_id)
        general_scope = (
            plan._address_scope(
                binding, str(address.parent.namespace_id), str(address.host)
            )
            if binding is not None
            else None
        )
        if binding is None:
            condition = (
                ("unknown", "invalid-binding")
                if device_id in plan.invalid_devices
                else ("outside-scope", "no-current-device-binding")
            )
        elif general_scope[0] == "outside-scope":
            condition = general_scope
        elif (
            outcome is None
            or not outcome.projection.interfaces_complete
            or not outcome.projection.addresses_complete
        ):
            condition = ("unknown", "collection-incomplete")
        elif not interface_names:
            condition = ("unknown", "missing-address-scope-interface")
        else:
            scopes = {
                plan._address_scope(
                    binding, str(address.parent.namespace_id), str(address.host), name
                )
                for name in interface_names
            }
            conditions.extend(scopes)
            continue
        conditions.append(condition)
    if not complete:
        conditions.append(("unknown", "missing-address-scope-interface"))
    unknown = sorted(c for c in conditions if c[0] == "unknown")
    if unknown:
        return unknown[0], names
    if all(c[0] == "outside-scope" for c in conditions):
        return min(conditions), names
    if any(c[0] != "covered" for c in conditions):
        return ("unknown", "collection-incomplete"), names
    return ("covered", "eligible-collection"), names


def absence(plan, address, *, recheck=False):
    condition, names = coverage(plan, address)
    if condition[0] != "covered" or address.interface_assignments.exists():
        return False
    for device_id in sorted(names):
        if recheck:
            plan.check_binding(device_id)
            plan.check_checkpoint(device_id)
        if not plan.absence(
            device_id,
            address=str(address.host),
            namespace_id=str(address.parent.namespace_id),
        ):
            return False
    return True
