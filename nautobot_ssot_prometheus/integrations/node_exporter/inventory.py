"""Prepare native source/destination snapshots; writes live in DiffSync hooks."""

from collections import Counter, defaultdict
from ipaddress import ip_address, ip_network

from django.utils import timezone
from nautobot.dcim.models import Device, Interface
from nautobot.extras.models import ObjectMetadata
from nautobot.ipam.models import IPAddress, IPAddressToInterface, Prefix

from . import lifecycle, metadata, shared_addresses
from .bindings import BindingError, _address_in_scope
from .diffsync import (
    InventoryAdapter,
    NativeAddress,
    NativeAssignment,
    NativeCoverage,
    NativeInterface,
    SourceAdapter,
)


class InventoryPlan:
    """One immutable collection's diff and safe per-record hold reporting."""

    def __init__(self, integration, outcomes, job):
        self.integration, self.outcomes, self.job = integration, tuple(outcomes), job
        self.integration_id = str(integration.pk)
        self.types = metadata.validate_schema()
        loaded = metadata.load_bindings(self.integration_id)
        self.bindings = {item.device_id: item for item in loaded.bindings}
        self.held = list(loaded.held)
        self.invalid_devices = {row["device_id"] for row in loaded.held}
        self.at = getattr(job, "evaluation_time", timezone.now().timestamp())
        self.by_device = {}
        self.interface_candidates = {}
        self.interface_ids = {}
        self.address_devices = {}
        self.address_parents = {}
        self.address_owners = {}
        self.address_ids = {}
        self.address_interfaces = defaultdict(set)
        self.confirmed_links = set()
        self.failed_records = set()
        self.coverage_devices = {}
        self.checkpoints = {}
        self.evidence = {}
        # Set only while build() runs (read-only); apply-time callers reread.
        self.assignment_history = None
        self.source_adapter = SourceAdapter(name="Prometheus node_exporter")
        self.target_adapter = InventoryAdapter(plan=self)
        self.client = getattr(job, "prometheus_client", None)
        self._owns_client = False

    def refresh(self):
        """Return a newly prepared plan against applied native state."""
        return prepare(self.integration, self.outcomes, self.job)

    def hold(self, reason, **identity):
        entry = metadata.held_entry(reason, **identity)
        if entry not in self.held:
            self.held.append(entry)

    def check_binding(self, device_id):
        """Write-time scope validation; caller already holds the Device lock."""
        row = metadata.read(
            Device.objects.get(pk=device_id), metadata.BINDING, self.integration_id
        )
        if row is None or device_id not in self.bindings:
            raise metadata.MetadataError("binding-changed")
        from nautobot_ssot_prometheus.integrations.node_exporter.bindings import (
            Binding,
            BindingError,
        )

        try:
            current = Binding.from_dict(device_id, row.value)
        except BindingError:
            raise metadata.MetadataError("binding-changed") from None
        if current.scope_revision() != self.bindings[device_id].scope_revision():
            raise metadata.MetadataError("binding-changed")

    def check_checkpoint(self, device_id):
        """A newer failure/scope reset invalidates an already calculated diff."""
        device = Device.objects.get(pk=device_id)
        row = metadata.read(device, metadata.COVERAGE, self.integration_id)
        if row is None:
            raise metadata.MetadataError("coverage-changed")
        metadata.validate_coverage(device, row.value)
        since = row.value["eligible_since"]
        if (
            since is None
            or row.value["scope_revision"] != self.bindings[device_id].scope_revision()
            or lifecycle.timestamp(since) != self.checkpoints.get(device_id)
        ):
            raise metadata.MetadataError("coverage-changed")

    @staticmethod
    def find_prefix(namespace_id, host):
        # Native netfields lookups are backend-specific. The native prefix value
        # supplies exact family/containment checks without creating a parent.
        address = ip_address(host)
        matches = [
            p
            for p in Prefix.objects.filter(
                namespace_id=namespace_id, ip_version=address.version
            )
            if address in ip_network(str(p.prefix))
        ]
        matches.sort(key=lambda p: p.prefix_length, reverse=True)
        if not matches:
            raise metadata.MetadataError("missing-prefix")
        if len(matches) > 1 and matches[0].prefix_length == matches[1].prefix_length:
            raise metadata.MetadataError("ambiguous-prefix")
        return matches[0]

    def lock_address_devices(self, key, extra=()):
        """Use one lock order for shared endpoints, including their creator."""
        if key not in self.address_devices:
            raise metadata.MetadataError("ownership-conflict")
        device_ids = {d for d, _ in self.address_interfaces.get(key, ())}
        device_ids.update(extra)
        device_ids.add(self.address_devices[key])
        obj = IPAddress.objects.filter(parent__namespace_id=key[0], host=key[1]).first()
        if obj is not None:
            names, _ = shared_addresses.participants(self, obj)
            device_ids.update(names)
        list(
            Device.objects.select_for_update().filter(pk__in=device_ids).order_by("pk")
        )

    def check_address(self, obj, key):
        owner = metadata.address_ownership(obj, self.integration_id)
        if (
            owner.value["device_id"] != self.address_devices[key]
            or (key in self.address_ids and str(obj.pk) != self.address_ids[key])
            or (
                key in self.address_owners
                and any(
                    owner.value[field] != self.address_owners[key][field]
                    for field in ("device_id", "created_by_job_id", "integration_id")
                )
            )
            or str(obj.parent_id) != self.address_parents[key]
        ):
            raise metadata.MetadataError("ownership-conflict")
        return owner

    def check_interface(self, obj, device_id, name):
        metadata.ownership(obj, self.integration_id, device_id)
        if str(obj.pk) != self.interface_ids.get((device_id, name)):
            raise metadata.MetadataError("ownership-conflict")

    def verify_address_interface(self, namespace_id, host):
        available = False
        for device_id, name in sorted(self.address_interfaces[(namespace_id, host)]):
            self.check_binding(device_id)
            obj = (
                Interface.objects.select_for_update()
                .filter(device_id=device_id, name=name)
                .first()
            )
            if obj is not None:
                try:
                    self.check_interface(obj, device_id, name)
                    if (
                        "interface",
                        NativeInterface.create_unique_id(
                            device_id=device_id, name=name
                        ),
                    ) not in self.failed_records:
                        available = True
                except metadata.MetadataError:
                    pass
        if not available:
            raise metadata.MetadataError("interface-unavailable")

    @staticmethod
    def _address_scope(binding, namespace_id, host, interface=None):
        """Shared coverage/lifecycle gate; missing interface evidence is not absence."""
        if binding.address_scopes is None and namespace_id != binding.namespace_id:
            return "outside-scope", "namespace-outside-scope"
        if not _address_in_scope(ip_address(host)):
            return "outside-scope", "address-outside-scope"
        if interface is not None:
            selection = binding.select(interface)
            if selection == "excluded":
                return "outside-scope", "interface-excluded"
            if selection != "included":
                return "unknown", "unmatched-interface-selection"
        elif binding.address_scopes is not None:
            return "unknown", "missing-address-scope-interface"
        try:
            resolved = binding._namespace_for(interface, host)
        except BindingError as error:
            return "unknown", error.code
        if resolved != namespace_id:
            return "outside-scope", "namespace-outside-scope"
        return "covered", "eligible-collection"

    def _same_detached_checkpoint(self, binding, detached):
        device = Device.objects.get(pk=binding.device_id)
        row = metadata.read(device, metadata.COVERAGE, self.integration_id)
        if row is None:
            return False
        metadata.validate_coverage(device, row.value)
        previous = (
            lifecycle.changes(row)
            .filter(time__lte=detached.time)
            .order_by("-time")
            .first()
        )
        data = previous.object_data_v2 if previous is not None else None
        if not isinstance(data, dict):
            return False
        value = data.get("value")
        metadata.validate_coverage(device, value)
        return (
            value["integration_id"] == self.integration_id
            and value["coverage"] == row.value["coverage"] == "covered"
            and value["scope_revision"]
            == row.value["scope_revision"]
            == binding.scope_revision()
            and value["eligible_since"] is not None
            and value["eligible_since"] == row.value["eligible_since"]
        )

    def _owned_unlink(self, interface, address, detached):
        row = metadata.read(interface, metadata.ASSIGNMENTS, self.integration_id)
        if row is None:
            return False
        # Native history coalesces this row's edits within a request, retaining
        # the first edit's timestamp. It may precede this particular IP unlink.
        changes = list(
            lifecycle.changes(row).filter(request_id=detached.request_id)[:2]
        )
        if len(changes) != 1:
            return False
        after = changes[0]
        if after.change_context != "job" or after.action != "update":
            return False
        before = (
            lifecycle.changes(row)
            .exclude(request_id=detached.request_id)
            .filter(time__lt=after.time)
            .order_by("-time")
            .first()
        )
        maps = []
        for change in (before, after):
            data = change.object_data_v2 if change is not None else None
            value = data.get("value") if isinstance(data, dict) else None
            if (
                not isinstance(value, dict)
                or value.keys() != {"schema_version", "integration_id", "assignments"}
                or type(value["schema_version"]) is not int
                or value["schema_version"] != 1
                or value["integration_id"] != self.integration_id
                or not isinstance(value["assignments"], dict)
            ):
                return False
            assignments = value["assignments"]
            seen = set()
            for key, entry in assignments.items():
                metadata.uuid_string(key)
                if not isinstance(entry, dict) or entry.keys() != {
                    "ip_address_id",
                    "created_by_job_id",
                }:
                    return False
                metadata.uuid_string(entry["created_by_job_id"])
                ip_id = metadata.uuid_string(entry["ip_address_id"])
                if ip_id in seen:
                    return False
                seen.add(ip_id)
            maps.append(assignments)
        prior, current = maps
        target = [
            key
            for key, entry in prior.items()
            if entry["ip_address_id"] == str(address.pk)
        ]
        # Other well-formed assignments may be added/removed in this request.
        # Surviving assignment identities cannot change endpoints or creators;
        # this IP's unique owned entry must disappear, without a replacement.
        return (
            len(target) == 1
            and target[0] not in current
            and all(
                entry["ip_address_id"] != str(address.pk) for entry in current.values()
            )
            and all(prior[key] == current[key] for key in prior.keys() & current.keys())
        )

    def coverage_value(self, obj, device_id):
        binding = self.bindings.get(device_id)
        outcome = self.by_device.get(device_id)
        address_scope = (
            shared_addresses.coverage(self, obj)[0]
            if isinstance(obj, IPAddress)
            else None
        )
        coverage, reason = "covered", "eligible-collection"
        if address_scope is not None:
            coverage, reason = address_scope
        elif binding is None:
            coverage, reason = (
                ("unknown", "invalid-binding")
                if device_id in self.invalid_devices
                else ("outside-scope", "no-current-device-binding")
            )
        elif isinstance(obj, Interface) and binding.select(obj.name) != "included":
            if binding.select(obj.name) == "excluded":
                coverage, reason = "outside-scope", "interface-excluded"
            else:
                coverage, reason = "unknown", "unmatched-interface-selection"
        elif (
            outcome is None
            or not outcome.projection.interfaces_complete
            or (
                not isinstance(obj, Interface)
                and not outcome.projection.addresses_complete
            )
        ):
            coverage, reason = "unknown", "collection-incomplete"
        value = {
            "schema_version": 1,
            "integration_id": self.integration_id,
            "coverage": coverage,
            "reason": reason,
            "job_result_id": str(self.job.job_result.pk),
            "job_url": self.job.job_result.get_absolute_url(),
        }
        old = metadata.read(obj, metadata.COVERAGE, self.integration_id)
        if old is not None:
            metadata.validate_coverage(obj, old.value)
        if isinstance(obj, Device):
            revision = binding.scope_revision() if binding else None
            since = None
            if coverage == "covered":
                if (
                    old
                    and old.value.get("scope_revision") == revision
                    and old.value.get("eligible_since") is not None
                ):
                    since = old.value["eligible_since"]
                    if lifecycle.timestamp(since) > self.at:
                        raise metadata.MetadataError("invalid-coverage-checkpoint")
                else:
                    since = lifecycle.utc_timestamp(self.at)
            value.update(scope_revision=revision, eligible_since=since)
            # Only an already-applied checkpoint can authorize an absence action.
            self.checkpoints[device_id] = (
                lifecycle.timestamp(since)
                if old and old.value.get("eligible_since") == since and since
                else None
            )
        keys = set(value) - {"job_result_id", "job_url"}
        if old is not None and all(old.value.get(key) == value[key] for key in keys):
            return old.value
        return value

    def initial_coverage(self, obj, device_id):
        metadata.write(
            obj,
            metadata.COVERAGE,
            self.integration_id,
            self.coverage_value(obj, device_id),
            self.types,
        )

    def add_coverage(self, obj, device_id):
        try:
            value = self.coverage_value(obj, device_id)
            old = metadata.read(obj, metadata.COVERAGE, self.integration_id)
            ids = {"object_label": obj._meta.label_lower, "object_id": str(obj.pk)}
            self.coverage_devices[(ids["object_label"], ids["object_id"])] = device_id
            self.source_adapter.add(NativeCoverage(**ids, value=value))
            if old is not None:
                self.target_adapter.add(
                    NativeCoverage(**ids, value=old.value, pk=old.pk)
                )
        except metadata.MetadataError as error:
            self.hold(error.code, device_id=device_id, obj=obj)
            if isinstance(obj, Device):
                self.checkpoints[device_id] = None

    def absence(self, device_id, *, interface=None, address=None, namespace_id=None):
        outcome = self.by_device.get(device_id)
        since = self.checkpoints.get(device_id)
        if (
            outcome is None
            or outcome.target is None
            or since is None
            or self.at - since < 3600
        ):
            return False
        if not outcome.projection.interfaces_complete or (
            address is not None and not outcome.projection.addresses_complete
        ):
            return False
        try:
            if device_id not in self.evidence:
                if self.client is None:
                    from nautobot_ssot_prometheus.native.connection import (
                        connection_from_integration,
                    )
                    from nautobot_ssot_prometheus.transport import PrometheusClient

                    self.client = PrometheusClient(
                        connection_from_integration(self.integration)
                    )
                    self._owns_client = True
                self.evidence[device_id] = lifecycle.AbsenceEvidence(
                    self.client, outcome, since, self.at
                )
            return self.evidence[device_id].confirmed(
                interface=interface, address=address, namespace_id=namespace_id
            )
        except metadata.MetadataError as error:
            self.hold(
                error.code, device_id=device_id, interface=interface, address=address
            )
            return False

    def target_status(self, obj, device_id, desired):
        if obj.status.name == desired:
            return desired
        transition_from = (
            "Active"
            if desired != "Active"
            else ("Decommissioning" if isinstance(obj, Interface) else "Deprecated")
        )
        if obj.status.name != transition_from:
            return obj.status.name
        try:
            lifecycle.lifecycle_allowed(
                obj, metadata.ownership(obj, self.integration_id, device_id)
            )
            return desired
        except metadata.MetadataError as error:
            self.hold(error.code, device_id=device_id, obj=obj)
            return obj.status.name

    def retain(self, instance):
        self.target_adapter.add(instance)
        self.source_adapter.add(
            type(instance)(**instance.model_dump(exclude={"adapter"}))
        )

    def replace_source(self, instance):
        old = self.source_adapter.get_or_none(type(instance), instance.get_unique_id())
        if old is not None:
            self.source_adapter.remove(old)
        self.source_adapter.add(instance)

    def owned_records(self, model):
        from django.contrib.contenttypes.models import ContentType

        ids = ObjectMetadata.objects.filter(
            metadata_type=self.types[metadata.OWNERSHIP],
            assigned_object_type=ContentType.objects.get_for_model(model),
            _value__integration_id=self.integration_id,
        ).values_list("assigned_object_id", flat=True)
        return model.objects.filter(pk__in=ids).select_related("status")

    def build(self):
        counts = Counter(item.binding.device_id for item in self.outcomes)
        for outcome in self.outcomes:
            binding = self.bindings.get(outcome.binding.device_id)
            if (
                binding is None
                or binding != outcome.binding
                or counts[binding.device_id] != 1
            ):
                self.hold("invalid-binding", device_id=outcome.binding.device_id)
                continue
            self.by_device[binding.device_id] = outcome
            for item in outcome.projection.held:
                self.hold(
                    item.reason,
                    device_id=binding.device_id,
                    interface=item.interface,
                    address=item.address,
                )
        owned_interfaces = list(self.owned_records(Interface))
        owned_addresses = list(self.owned_records(IPAddress))
        device_ids = set(self.bindings)
        valid_interfaces, valid_addresses = [], []
        for obj in (*owned_interfaces, *owned_addresses):
            try:
                row = metadata.read(obj, metadata.OWNERSHIP, self.integration_id)
                device_id = metadata.uuid_string(row.value.get("device_id"))
                metadata.ownership(obj, self.integration_id, device_id)
                if isinstance(obj, Interface) and str(obj.device_id) != device_id:
                    raise metadata.MetadataError("ownership-conflict")
                if isinstance(obj, IPAddress) and obj.parent_id is None:
                    raise metadata.MetadataError("missing-prefix")
                device_ids.add(device_id)
                (
                    valid_interfaces if isinstance(obj, Interface) else valid_addresses
                ).append(obj)
            except metadata.MetadataError as error:
                self.hold(error.code, obj=obj)
        owned_interfaces, owned_addresses = valid_interfaces, valid_addresses
        # Existing Device coverage remains discoverable after bindings disappear.
        device_ids.update(
            str(pk)
            for pk in ObjectMetadata.objects.filter(
                metadata_type=self.types[metadata.COVERAGE],
                assigned_object_type__model="device",
                _value__integration_id=self.integration_id,
            ).values_list("assigned_object_id", flat=True)
        )
        for obj in Device.objects.filter(pk__in=device_ids):
            self.add_coverage(obj, str(obj.pk))
        interface_objects = {
            (str(obj.device_id), obj.name): obj for obj in owned_interfaces
        }
        for device_id, outcome in self.by_device.items():
            for candidate in outcome.projection.interfaces:
                key = (device_id, candidate.name)
                self.interface_candidates[key] = candidate
                if key not in interface_objects:
                    obj = (
                        Interface.objects.filter(
                            device_id=device_id, name=candidate.name
                        )
                        .select_related("status")
                        .first()
                    )
                    if obj is not None:
                        interface_objects[key] = obj
        eligible_interfaces = set()
        for key in set(interface_objects) | set(self.interface_candidates):
            obj, candidate = (
                interface_objects.get(key),
                self.interface_candidates.get(key),
            )
            device_id, name = key
            if obj is None:
                self.source_adapter.add(
                    NativeInterface(
                        device_id=device_id,
                        name=name,
                        mac_address=candidate.mac_address,
                        mtu=candidate.mtu,
                    )
                )
                eligible_interfaces.add(key)
                continue
            try:
                metadata.ownership(obj, self.integration_id, device_id)
            except metadata.MetadataError as error:
                self.hold(error.code, device_id=device_id, obj=obj, interface=name)
                continue
            state = NativeInterface(
                device_id=device_id,
                name=name,
                mac_address=str(obj.mac_address).lower() if obj.mac_address else None,
                mtu=obj.mtu,
                status=obj.status.name,
                pk=obj.pk,
            )
            self.interface_ids[key] = str(obj.pk)
            self.retain(state)
            self.add_coverage(obj, device_id)
            if candidate is not None:
                eligible_interfaces.add(key)
                values = {"status": self.target_status(obj, device_id, "Active")}
                for field in ("mac_address", "mtu"):
                    if getattr(candidate, field) is not None:
                        values[field] = getattr(candidate, field)
                self.replace_source(state.model_copy(update=values))
            elif (
                device_id in self.bindings
                and self.bindings[device_id].select(name) == "included"
                and self.absence(device_id, interface=name)
            ):
                self.replace_source(
                    state.model_copy(
                        update={
                            "status": self.target_status(
                                obj, device_id, "Decommissioning"
                            )
                        }
                    )
                )
        addresses = {}
        for device_id, outcome in self.by_device.items():
            for candidate in outcome.projection.addresses:
                try:
                    namespace_id = outcome.binding._namespace_for(
                        candidate.interface, candidate.address
                    )
                except BindingError as error:
                    self.hold(
                        error.code,
                        device_id=device_id,
                        interface=candidate.interface,
                        address=candidate.address,
                        model="ipam.ipaddress",
                    )
                    continue
                key = (namespace_id, candidate.address)
                addresses.setdefault(key, []).append((device_id, candidate))
        # Destination ownership cannot erase valid source evidence of a shared
        # address. Detect conflicts before filtering by writable interfaces.
        ambiguous_addresses = {
            key
            for key, observations in addresses.items()
            if len({candidate.prefix_length for device_id, candidate in observations})
            != 1
        }
        address_objects = {
            (str(obj.parent.namespace_id), str(obj.host)): obj
            for obj in owned_addresses
        }
        for key in addresses:
            matches = list(
                IPAddress.objects.filter(
                    parent__namespace_id=key[0], host=key[1]
                ).select_related("status")
            )
            if len(matches) > 1:
                self.hold("ambiguous-address", address=key[1], model="ipam.ipaddress")
                addresses[key] = []
            elif matches:
                address_objects[key] = matches[0]
        eligible_addresses = set()
        for key in set(address_objects) | set(addresses):
            obj, observations = address_objects.get(key), addresses.get(key, [])
            candidates = [
                (device_id, candidate)
                for device_id, candidate in observations
                if (device_id, candidate.interface) in eligible_interfaces
            ]
            device_id = min((d for d, _ in candidates), default=None)
            if obj is not None:
                try:
                    row = metadata.address_ownership(obj, self.integration_id)
                    device_id = row.value["device_id"]
                    self.address_owners[key] = dict(row.value)
                    self.address_ids[key] = str(obj.pk)
                    self.address_parents[key] = str(obj.parent_id)
                except metadata.MetadataError as error:
                    self.hold(error.code, device_id=device_id, obj=obj, address=key[1])
                    continue
            if device_id is None:
                continue
            self.address_devices[key] = device_id
            if key not in ambiguous_addresses:
                self.address_interfaces[key].update(
                    (d, c.interface) for d, c in candidates
                )
            if obj is not None:
                state = NativeAddress(
                    namespace_id=key[0],
                    host=key[1],
                    mask_length=obj.mask_length,
                    status=obj.status.name,
                    pk=obj.pk,
                )
                self.retain(state)
                self.add_coverage(obj, device_id)
            if key in ambiguous_addresses:
                for observed_device_id in {d for d, _ in observations}:
                    self.hold(
                        "cross-device-address-conflict",
                        device_id=observed_device_id,
                        address=key[1],
                        model="ipam.ipaddress",
                    )
                continue
            if candidates:
                try:
                    prefix = self.find_prefix(*key)
                    if obj is not None and prefix.pk != obj.parent_id:
                        raise metadata.MetadataError("ambiguous-prefix")
                    self.address_parents[key] = str(prefix.pk)
                except metadata.MetadataError as error:
                    self.hold(
                        error.code,
                        device_id=device_id,
                        address=key[1],
                        model="ipam.ipaddress",
                    )
                    continue
                eligible_addresses.add(key)
                self.replace_source(
                    NativeAddress(
                        namespace_id=key[0],
                        host=key[1],
                        mask_length=candidates[0][1].prefix_length,
                        status=self.target_status(obj, device_id, "Active")
                        if obj
                        else "Active",
                        pk=obj.pk if obj else None,
                    )
                )
            elif (
                not observations
                and obj is not None
                and shared_addresses.absence(self, obj)
            ):
                self.replace_source(
                    state.model_copy(
                        update={
                            "status": self.target_status(obj, device_id, "Deprecated")
                        }
                    )
                )
        # Load all links on owned interfaces, including foreign/manual links, so
        # they can be retained explicitly and never inferred to be deletions.
        current_links = {}
        for interface_key, interface in interface_objects.items():
            device_id, name = interface_key
            try:
                metadata.ownership(interface, self.integration_id, device_id)
                provenance = metadata.assignment_map(interface, self.integration_id)
            except metadata.MetadataError as error:
                self.hold(
                    error.code, device_id=device_id, obj=interface, interface=name
                )
                continue
            for link in IPAddressToInterface.objects.filter(
                interface=interface
            ).select_related("ip_address__parent"):
                key = (
                    device_id,
                    name,
                    str(link.ip_address.parent.namespace_id),
                    str(link.ip_address.host),
                )
                state = NativeAssignment(
                    device_id=device_id,
                    name=name,
                    namespace_id=key[2],
                    host=key[3],
                    pk=link.pk,
                )
                self.retain(state)
                current_links[key] = link
                entry = provenance.get(str(link.pk))
                if not entry or entry["ip_address_id"] != str(link.ip_address_id):
                    self.hold(
                        "assignment-ownership-conflict",
                        device_id=device_id,
                        obj=link,
                        interface=name,
                        address=key[3],
                    )
                    continue
                try:
                    metadata.address_ownership(link.ip_address, self.integration_id)
                except metadata.MetadataError as error:
                    self.hold(error.code, device_id=device_id, obj=link)
                    continue
                binding = self.bindings.get(device_id)
                present = any(
                    d == device_id and c.interface == name
                    for d, c in addresses.get((key[2], key[3]), [])
                )
                if (
                    not present
                    and (key[2], key[3]) not in ambiguous_addresses
                    and binding
                    and self._address_scope(binding, key[2], key[3], name)[0]
                    == "covered"
                    and self.absence(device_id, interface=name, address=key[3])
                ):
                    self.source_adapter.remove(
                        self.source_adapter.get(NativeAssignment, state.get_unique_id())
                    )
                    self.confirmed_links.add(str(link.pk))
        for key in eligible_addresses:
            for device_id, name in self.address_interfaces[key]:
                if (device_id, name, *key) not in current_links:
                    self.source_adapter.add(
                        NativeAssignment(
                            device_id=device_id,
                            name=name,
                            namespace_id=key[0],
                            host=key[1],
                        )
                    )


def prepare(integration, outcomes, job) -> InventoryPlan:
    """Read native state and raw source history; never write during preview."""
    plan = InventoryPlan(integration, outcomes, job)
    try:
        plan.assignment_history = shared_addresses._load_assignment_history(plan)
        plan.build()
    finally:
        plan.assignment_history = None
        if plan._owns_client:
            plan.client.close()
    return plan
