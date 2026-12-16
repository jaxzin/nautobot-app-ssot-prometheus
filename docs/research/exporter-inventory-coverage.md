# Exporter inventory coverage and extension boundaries

Research date: 2026-09-21. Audience: maintainers choosing sources for Nautobot
inventory. This is a source-capability assessment, not a deployment inventory.
Only node_exporter interface ingestion is the initial app implementation scope.
All other sources are independent follow-ups within the Prometheus SSoT project.

## Start with node_exporter

### Deployment prerequisite

Fleet scrape coverage and interface-address metrics are deployment prerequisites.
This research does not establish current runtime coverage. Its bounded evidence
found missing `node_network_address_info` and seven healthy node-exporter
targets, not complete coverage of the managed fleet.

The cluster repository owns cluster exporter configuration and scrape discovery.
Host repositories own exporter installation and configuration outside the cluster.
Check installation and scrape registration separately for each supported host;
a missing scrape target does not prove that no exporter is installed. Preserve
lightweight-node monitoring constraints and avoid duplicate exporters or new
network exposure. Treat specialized hosts' intended configuration as part of the
inventory and coordinate any required live verification with their availability.

Completion requires exporter and scrape deployment through their owning CI paths,
verified interface/address metrics in Prometheus, and successful native-object
ingestion through the Prometheus SSoT connector. Healthy UniFi and Tailscale
imports do not satisfy this deliverable. The approved collection contract requires
an unfiltered feed of required inventory metrics and labels, with inventory
exclusions applied in the SSoT connector. Owning deployment CI verifies host
visibility, collector enablement, and preservation of required samples and
labels, including deployed configuration checks. Unrelated telemetry may still
be filtered. This is a deployment contract, not automatic SSoT filter discovery;
unmanaged configuration drift can evade runtime checks. No synchronized
upstream-filter description or additional collector is required.

### Source capabilities

The existing exporter can contribute more than interface names and counters.
Coverage depends on OS, enabled collectors, permissions, host mounts, hardware,
and metric relabeling. Pin the exporter version and inspect live metric labels
before declaring a field available.

| Inventory area | Available evidence | Limitation |
| --- | --- | --- |
| Interfaces | `netclass`, `netdev` address-info, optional `ethtool`: MAC, MTU, IP/prefix, driver, firmware, bus and link capabilities | No complete bridge/VLAN/bond membership graph; current speed is not physical media type |
| Host identity and platform | `uname`, `os`, DMI; CPU and memory collectors | DMI can be absent on SBCs or restricted; observed names are not identity bindings |
| Disks and NVMe | `node_disk_info` includes WWN/model/serial/revision/rotational labels when available; NVMe controller facts | udev/sysfs access matters; kernel names such as `sda` are not stable disk identities |
| Filesystems and logical storage | Filesystem capacity/mount facts; disk filesystem and device-mapper metadata where supplied | Filesystem capacity is not raw disk capacity; these facts do not establish the complete storage dependency graph |

Sources: [collectors](https://github.com/prometheus/node_exporter),
[released ethtool implementation](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/ethtool_linux.go),
[released disk metadata](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/diskstats_linux.go),
[DMI](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/dmi.go),
[NVMe](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/nvme_linux.go).

Recommendation: assess these collectors now so the design does not assume all
records are Interfaces. Add native-record mappings deliberately rather than
copying every metric into ObjectMetadata. Host/component observations are a
proposed next scope, not an already approved native schema.

## Highest-value complementary sources

| Source | What it can add | Design consequence |
| --- | --- | --- |
| [smartctl_exporter](https://github.com/prometheus-community/smartctl_exporter/blob/master/metrics.go) | Disk model, serial, protocol, firmware, form factor, rotation rate and physical capacity | A host has multiple components; preserve disk identity through device-path changes. Do not infer pool membership or redundancy from SMART data |
| [snmp_exporter](https://github.com/prometheus/snmp_exporter/blob/main/generator/generator.yml) | IF-MIB port names/descriptions/types and state; further hardware/topology data depends on supported MIBs and configured walks | An exporter can serve many managed targets. Bind the managed device, not the exporter process; ifIndex is scoped and may change. Preserve UniFi field ownership |
| [windows_exporter](https://github.com/prometheus-community/windows_exporter/blob/master/docs/collector.net.md) | NIC identity/MAC, interface addresses, routes and link observations; other collectors cover Windows host/storage facts | It has a different metric schema. Published address metrics list no prefix-length label, so do not promise direct IPAM equivalence with node_exporter |
| [Redfish exporter](https://github.com/sapcc/redfish-exporter/blob/main/docs/redfish-metrics-reference.md) | On supported BMCs: server/chassis identity, disks, DIMMs, NIC cards, controllers, PSUs, firmware and component identifiers | BMC target and OS target can represent the same physical host; reconcile explicitly. Vendor coverage varies. Select a concrete exporter/version before committing to its metric schema |

These are open-source candidates, not ready-made Nautobot SSoT integrations.
Introducing them can require device access, host privileges or a new read-only
credential. No such access changes are authorized by this assessment.

Prefer Redfish over IPMI for a rich component inventory when supported. The
[community IPMI exporter](https://github.com/prometheus-community/ipmi_exporter/blob/master/docs/metrics.md)
focuses on sensors, power, BMC details and health. It is useful monitoring but
does not replace a complete hardware inventory.

## Workload and accelerator sources

| Source | Potential inventory use | Boundary |
| --- | --- | --- |
| [kube-state-metrics](https://github.com/kubernetes/kube-state-metrics) | Node facts, workload ownership/placement, services and PV/PVC facts from Kubernetes objects | One target emits many objects; preserve cluster and object identity. Kubernetes inventory needs its own native-model contract. The direct Kubernetes API can retain richer relationships than metrics |
| [libvirt_exporter](https://github.com/fitbeard/libvirt_exporter) | VM/domain and virtual disk/interface observations on libvirt hosts | Candidate for later evaluation, not a selected implementation. Confirm a maintained release and its actual identifiers/metrics; do not infer support for every hypervisor |
| [DCGM exporter](https://github.com/NVIDIA/dcgm-exporter) | Supported NVIDIA GPU identity and accelerator observations | Hardware support is specific; do not assume Jetson/SBC coverage. Telemetry is not the complete PCI/component graph |

For Kubernetes storage examples see the published
[PV metrics](https://github.com/kubernetes/kube-state-metrics/blob/main/docs/metrics/storage/persistentvolume-metrics.md).
For node fields see [node metrics](https://github.com/kubernetes/kube-state-metrics/blob/main/docs/metrics/cluster/node-metrics.md).

Application exporters and blackbox probes are not the primary inventory source
for service purpose, administrator procedures, or dependency intent. A process
metric or successful probe does not establish a dependency relationship.
Prefer the owning system's API or curated Git data when that is more complete.

## Design requirements that matter now

1. **Separate transport and schema.** Share the idea of a Prometheus query client,
   but keep exporter-specific interpretation and Nautobot projection independent.
   Future adapters need explicit metric versions, required/optional capabilities,
   and their own SSoT job/history inside the app. Encapsulate each integration's
   datasets, queries, source/destination mappings, policy, tests, and documentation
   under its own repository subpackage and associated test/docs directories.
   Integrations use private shared services, never sibling integration internals.
   Use native SSoT mechanisms; an external adapter loader, public extension API,
   independent packages, and user-defined mapping language remain out of scope.
2. **Keep target, asset and component identities distinct.** A scrape target can
   emit one host, many managed devices, many components, or an entire cluster.
   Replica Prometheus series must not create duplicate inventory. Labels such as
   `instance`, `device`, `nic`, and `ifIndex` have source-specific meanings.
3. **Track provenance and ownership per fact.** Different sources can observe the
   same NIC or disk. First-owner-wins initially: later importers recognize the
   existing owner and do not overwrite it. Multi-source fusion is future work.
   Report source evidence and collection failures through native SSoT history,
   logs, job artifacts, and supported ObjectMetadata, separate from core inventory
   fields. Do not build a separate observation database. Native last-sync metadata
   records creates/updates, not every successful observation of unchanged data.
   Distinguish exporter scrape time from cached upstream collection time where
   the exporter exposes both. Collection failure never archives inventory;
   established entity absence follows reversible archival/reactivation rules.
   Obsolete source-owned IP-to-interface assignments use native deletion with
   SSoT history, preserving the endpoint records.
4. **Map inventory, not the monitoring database.** Prefer native Nautobot models
   where their semantics fit. Additional inventory facts require an approved
   custom field, relationship, or app-defined model. ObjectMetadata describes
   source provenance, ownership, and bindings, not unsupported hardware facts.
   Metadata associated with an entity is not a core inventory field. Freshness
   and coverage interpretation belongs to connector logic using native reporting.
   Leave unmapped facts in Prometheus and report the coverage gap.
   Keep counters, temperatures and utilization time series in Prometheus. Separate
   physical capacity, usable pool capacity and filesystem capacity to avoid
   double counting or inventing storage topology.
5. **Report coverage explicitly.** Distinguish collected, unsupported, disabled,
   inaccessible, filtered, stale and ambiguous facts where evidence permits;
   otherwise report the cause as unknown. Full topology, cable ends,
   pool membership, device purpose and recovery procedures are not guaranteed
   by any exporter. Preserve richer source APIs and curated records for those gaps.

## Recommended sequence

First deliver the explicitly scoped node_exporter interface adapter, including
assessment of its optional interface evidence. Then evaluate node_exporter host
facts and smartctl disk inventory. Evaluate SNMP/Windows/Redfish according to
actual fleet coverage; add workload and GPU sources only with explicit source
and native-model mappings.

This sequence does not claim that node_exporter alone fulfills comprehensive
homelab inventory. It preserves a usable first import while making every omitted
inventory category visible and leaving exporter-specific extension boundaries.

## Unsupported source categories

These source categories require separate designs and implementations. They do
not imply an external adapter interface and do not block the supported
node_exporter interface/IP integration.

### Host and hardware

- smartctl disk inventory
- Windows host inventory
- Redfish server components
- Broader node_exporter host and storage facts

### Network, workload and other hardware

- SNMP appliance and interface inventory
- Kubernetes object inventory
- libvirt VM inventory
- DCGM GPU inventory
- IPMI inventory-value assessment
