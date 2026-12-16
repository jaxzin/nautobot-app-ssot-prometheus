"""Pure node_exporter projection; no ORM, topology inference, or source writes."""

import math
import re
from collections import Counter
from dataclasses import dataclass
from ipaddress import ip_address

from .bindings import Binding, Target, _address_in_scope


@dataclass(frozen=True)
class Held:
    reason: str
    interface: str | None = None
    address: str | None = None


@dataclass(frozen=True)
class InterfaceCandidate:
    name: str
    type: str = "other"
    mac_address: str | None = None
    mtu: int | None = None


@dataclass(frozen=True)
class AddressCandidate:
    interface: str
    address: str
    prefix_length: int


@dataclass(frozen=True)
class Projection:
    interfaces: tuple[InterfaceCandidate, ...]
    addresses: tuple[AddressCandidate, ...]
    held: tuple[Held, ...]
    interfaces_complete: bool
    addresses_complete: bool


class _Invalid(ValueError):
    pass


def _finite(value):
    try:
        if isinstance(value, bool):
            raise TypeError
        number = float(value)
        if not math.isfinite(number):
            raise ValueError
        return number
    except (ValueError, TypeError, OverflowError):
        raise _Invalid from None


def _key(labels):
    if not isinstance(labels, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in labels.items()
    ):
        raise _Invalid
    return tuple(sorted((k, v) for k, v in labels.items() if k != "__name__"))


def _vector(data):
    if (
        not isinstance(data, dict)
        or data.get("resultType") != "vector"
        or not isinstance(data.get("result"), list)
    ):
        raise _Invalid
    values = {}
    for row in data["result"]:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("value"), list)
            or len(row["value"]) != 2
        ):
            raise _Invalid
        key = _key(row.get("metric"))
        if key in values:
            raise _Invalid
        # Keep malformed numeric field values isolated for optional-field holds.
        values[key] = row["value"]
    return values


def _samples(results, name, target, at, held, *, optional=False):
    if optional and name not in results and f"{name}:timestamp" not in results:
        return [], True
    try:
        values = _vector(results.get(name))
        stamps = _vector(results.get(f"{name}:timestamp"))
        if values.keys() != stamps.keys():
            raise _Invalid
    except _Invalid:
        held.append(Held(f"invalid-{name}-result"))
        return [], False
    rows, complete = [], True
    for key, (_, value) in values.items():
        labels = dict(key)
        try:
            stamp = _finite(stamps[key][1])
            if any(labels.get(k) != v for k, v in target.labels.items()):
                raise _Invalid
            if not 0 <= at - stamp <= 3 * target.scrape_interval:
                raise _Invalid
            rows.append((labels, value))
        except _Invalid:
            complete = False
            held.append(
                Held(f"stale-or-invalid-{name}-sample", interface=labels.get("device"))
            )
            # Retain identity even when the value is ineligible. Dropping the
            # row would let a conflicting fresh series win by elimination.
            rows.append((labels, None))
    return rows, complete


def _healthy(rows, collector=None):
    matching = [
        (labels, value)
        for labels, value in rows
        if collector is None or labels.get("collector") == collector
    ]
    try:
        return len(matching) == 1 and _finite(matching[0][1]) == 1
    except _Invalid:
        return False


def _unique_by_device(rows, held, name):
    counts = Counter(labels.get("device") for labels, _ in rows)
    valid = {}
    for labels, value in rows:
        device = labels.get("device")
        if not device or counts[device] != 1:
            held.append(Held(f"ambiguous-{name}", interface=device))
        else:
            valid[device] = (labels, value)
    return valid, all(device and count == 1 for device, count in counts.items())


def project(
    binding: Binding, target: Target, results: dict[str, dict], at: float
) -> Projection:
    """Project independently eligible fields; completeness gates later absence logic."""
    held = []
    try:
        at = _finite(at)
    except _Invalid:
        return Projection((), (), (Held("invalid-evaluation-time"),), False, False)
    up, up_ok = _samples(results, "up", target, at, held)
    collectors, collectors_ok = _samples(
        results, "node_scrape_collector_success", target, at, held
    )
    if not up_ok or not _healthy(up) or not _healthy(collectors, "netclass"):
        return Projection(
            (), (), (*held, Held("interface-collection-failed")), False, False
        )
    info, info_ok = _samples(results, "node_network_info", target, at, held)
    info_by_device, unique = _unique_by_device(info, held, "interface")
    interfaces_complete = info_ok and unique and bool(info_by_device)
    if not info_by_device:
        held.append(Held("empty-interface-enumeration"))
    mtu_rows, _ = _samples(
        results, "node_network_mtu_bytes", target, at, held, optional=True
    )
    mtu_by_device, _ = _unique_by_device(mtu_rows, held, "mtu")
    protocol_rows, _ = _samples(
        results, "node_network_protocol_type", target, at, held, optional=True
    )
    protocol_by_device, _ = _unique_by_device(protocol_rows, held, "protocol-type")
    interfaces = []
    for device, (labels, value) in sorted(info_by_device.items()):
        scope = binding.select(device)
        if scope == "excluded":
            continue
        if scope == "unmatched":
            held.append(Held("unmatched-interface-selection", interface=device))
            continue
        try:
            if _finite(value) != 1:
                raise _Invalid
        except _Invalid:
            interfaces_complete = False
            held.append(Held("invalid-interface-info", interface=device))
            continue
        mac = labels.get("address") or None
        if mac is not None:
            if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", mac):
                held.append(Held("invalid-mac", interface=device))
                mac = None
            else:
                mac = mac.lower()
        mtu = None
        if device in mtu_by_device:
            try:
                number = _finite(mtu_by_device[device][1])
                if not number.is_integer() or not 1 <= number <= 65536:
                    raise _Invalid
                mtu = int(number)
            except _Invalid:
                held.append(Held("invalid-mtu", interface=device))
        interface_type = "other"
        if device in protocol_by_device:
            try:
                protocol = _finite(protocol_by_device[device][1])
                if not protocol.is_integer() or protocol < 0:
                    raise _Invalid
                if protocol == 772:
                    interface_type = "virtual"
            except _Invalid:
                held.append(Held("invalid-protocol-type", interface=device))
        interfaces.append(InterfaceCandidate(device, interface_type, mac, mtu))

    if not _healthy(collectors, "netdev"):
        return Projection(
            tuple(interfaces),
            (),
            (*held, Held("address-collection-failed")),
            interfaces_complete,
            False,
        )
    address_rows, address_ok = _samples(
        results, "node_network_address_info", target, at, held
    )
    addresses_complete = interfaces_complete and collectors_ok and address_ok
    included = {item.name for item in interfaces}
    candidates = {}
    invalid_identities = set()
    identity_counts = Counter()
    for labels, _ in address_rows:
        try:
            raw_address = labels.get("address", "")
            if "%" in raw_address:
                raise ValueError
            identity_counts[(labels.get("device"), str(ip_address(raw_address)))] += 1
        except ValueError:
            # Invalid addresses are reported below; they cannot name a valid
            # destination identity or make one duplicate disappear.
            continue
    for labels, value in address_rows:
        device = labels.get("device")
        if not device:
            held.append(Held("missing-address-interface"))
            addresses_complete = False
            continue
        if binding.select(device) == "excluded":
            continue
        if device not in included:
            held.append(Held("address-interface-unavailable", interface=device))
            addresses_complete = False
            continue
        try:
            raw_address = labels.get("address", "")
            if "%" in raw_address:
                raise ValueError
            address = ip_address(raw_address)
            if not _address_in_scope(address):
                continue
            key = (device, str(address))
            if identity_counts[key] != 1:
                invalid_identities.add(key)
                addresses_complete = False
                held.append(
                    Held("ambiguous-address", interface=device, address=str(address))
                )
                continue
            if _finite(value) != 1:
                raise _Invalid
            mask = labels.get("netmask", "")
            if (
                not re.fullmatch(r"\d+", mask)
                or not 0 <= int(mask) <= address.max_prefixlen
            ):
                raise ValueError
            candidates[key] = AddressCandidate(device, str(address), int(mask))
        except (ValueError, _Invalid):
            addresses_complete = False
            held.append(Held("invalid-address", interface=device))
    addresses = tuple(
        candidate
        for key, candidate in sorted(candidates.items())
        if key not in invalid_identities
    )
    return Projection(
        tuple(interfaces),
        addresses,
        tuple(held),
        interfaces_complete,
        addresses_complete,
    )
