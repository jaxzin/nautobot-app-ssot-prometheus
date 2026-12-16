"""Native status provenance and raw-scrape disappearance confirmation."""

import math
from datetime import UTC, datetime
from ipaddress import ip_address

from django.contrib.contenttypes.models import ContentType
from nautobot.extras.models import ObjectChange

from nautobot_ssot_prometheus.transport import PrometheusError

from .bindings import BindingError
from .history import confirm_absence
from .metadata import MetadataError


def changes(obj):
    return ObjectChange.objects.filter(
        changed_object_type=ContentType.objects.get_for_model(obj),
        changed_object_id=obj.pk,
    )


def status_marker(obj, request_id):
    change = changes(obj).filter(request_id=request_id).order_by("-time").first()
    if change is None or str(change.object_data.get("status")) != str(obj.status_id):
        raise MetadataError("missing-lifecycle-history")
    return str(change.pk)


def lifecycle_allowed(obj, owner):
    marker = (
        changes(obj).filter(pk=owner.value["lifecycle_change_id"]).first()
        if owner.value["lifecycle_change_id"]
        else None
    )
    if marker is None or not marker.object_data.get("status"):
        raise MetadataError("missing-lifecycle-history")
    expected = str(marker.object_data["status"])
    if expected != str(obj.status_id):
        raise MetadataError("manual-lifecycle-status")
    for change in changes(obj).filter(time__gt=marker.time).order_by("time"):
        if not change.object_data.get("status"):
            raise MetadataError("missing-lifecycle-history")
        if str(change.object_data["status"]) != expected:
            raise MetadataError("manual-lifecycle-status")
    return True


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError
        return parsed.timestamp()
    except (ValueError, TypeError, AttributeError):
        raise MetadataError("invalid-coverage-checkpoint") from None


def utc_timestamp(at):
    return datetime.fromtimestamp(at, UTC).isoformat()


class AbsenceEvidence:
    """One per-binding raw history snapshot, fetched through the existing client."""

    def __init__(self, client, outcome, since, at):
        self.outcome, self.since, self.at = outcome, since, at
        self.data = {}
        interval = outcome.target.scrape_interval
        window = math.ceil(3600 + 3 * interval)
        for metric in (
            "up",
            "node_scrape_collector_success",
            "node_network_info",
            "node_network_address_info",
        ):
            try:
                data = client.query(
                    f"{outcome.binding.selector(metric)}[{window}s]", at
                )
                if data.get("resultType") != "matrix" or not isinstance(
                    data.get("result"), list
                ):
                    raise ValueError
                seen = set()
                for row in data["result"]:
                    labels = row["metric"]
                    if any(
                        labels.get(k) != v for k, v in outcome.target.labels.items()
                    ):
                        raise ValueError
                    if metric in (
                        "node_network_info",
                        "node_network_address_info",
                    ) and not labels.get("device"):
                        raise ValueError
                    if metric == "node_network_address_info":
                        raw_address = labels.get("address", "")
                        if "%" in raw_address:
                            raise ValueError
                        parsed_address = ip_address(raw_address)
                        mask = labels.get("netmask", "")
                        if (
                            not mask.isdecimal()
                            or not 0 <= int(mask) <= parsed_address.max_prefixlen
                        ):
                            raise ValueError
                    identity = tuple(sorted(labels.items()))
                    if identity in seen or not isinstance(row["values"], list):
                        raise ValueError
                    seen.add(identity)
                    for point in row["values"]:
                        if len(point) != 2 or any(
                            not math.isfinite(float(v)) for v in point
                        ):
                            raise ValueError
                        if not 0 <= float(point[0]) <= at:
                            raise ValueError
                        if (
                            metric in ("node_network_info", "node_network_address_info")
                            and float(point[1]) != 1
                        ):
                            raise ValueError
                self.data[metric] = data["result"]
            except (PrometheusError, ValueError, TypeError, KeyError):
                self.data[metric] = None

    def confirmed(self, *, interface=None, address=None, namespace_id=None):
        address_mode = address is not None
        projection = self.outcome.projection
        if (
            not projection.interfaces_complete
            or (address_mode and not projection.addresses_complete)
            or self.since is None
        ):
            return False
        health = {}
        for metric, label, channel in (
            ("up", None, "up"),
            ("node_scrape_collector_success", "netclass", "netclass"),
            *(
                (("node_scrape_collector_success", "netdev", "netdev"),)
                if address_mode
                else ()
            ),
        ):
            rows = self.data.get(metric)
            if rows is None:
                raise MetadataError("missing-absence-history")
            matches = [
                r
                for r in rows
                if label is None or r["metric"].get("collector") == label
            ]
            if len(matches) != 1:
                raise MetadataError("missing-absence-history")
            health[channel] = matches[0]["values"]
        # A healthy unfiltered enumeration must still contain loopback. Its raw
        # timestamps also establish that an empty result isn't a missing dataset.
        info = self.data.get("node_network_info")
        if info is None:
            raise MetadataError("missing-absence-history")
        loopback = [r for r in info if r["metric"].get("device") == "lo"]
        if len(loopback) != 1:
            raise MetadataError("missing-absence-history")
        health["enumeration"] = loopback[0]["values"]
        # The history predicate validates each channel's cadence and resets
        # eligibility after incomplete collection; identical clocks are not
        # required for independently timed evidence.
        metric = "node_network_address_info" if address_mode else "node_network_info"
        rows = self.data.get(metric)
        if rows is None:
            raise MetadataError("missing-absence-history")
        presence = []
        for row in rows:
            labels = row["metric"]
            if interface is not None and labels.get("device") != interface:
                continue
            if address_mode and str(ip_address(labels["address"])) != address:
                continue
            if address_mode and namespace_id is not None:
                # Keep health/enumeration evidence unfiltered. Only presence is
                # namespace-scoped, using the current interface-and-CIDR rules.
                try:
                    resolved = self.outcome.binding._namespace_for(
                        labels["device"], address
                    )
                except BindingError as error:
                    # Unresolved routing cannot establish authoritative absence.
                    raise MetadataError(error.code) from None
                if resolved != namespace_id:
                    continue
            presence.extend(row["values"])
        return confirm_absence(
            health, presence, self.since, self.at, self.outcome.target.scrape_interval
        )
