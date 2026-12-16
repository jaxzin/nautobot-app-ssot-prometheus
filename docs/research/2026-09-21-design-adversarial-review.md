# Prometheus SSoT design: adversarial review

## Scope and verdict

Reviewed the [design](../superpowers/specs/2026-09-21-prometheus-ssot-design.md)
for internal contradictions and compatibility with Nautobot, SSoT, Prometheus,
node_exporter, and the homelab repository configuration.

The native SSoT architecture is viable. The design defines assignment ownership,
scoped addresses, and reliable absence detection as explicit connector contracts.
The [decision record](2026-09-22-automated-decisions.md) resolves the remaining
schema and implementation choices. Apply uses roll-forward recovery. Obsolete
owned assignments may be deleted with native history, preserving their endpoints.
No custom observation subsystem is
needed to report sync attempts, differences, or failures.

This was a documentation and source review, not a live cluster audit or a runtime
test of the proposed connector. No cluster configuration, credentials, source
systems, or existing connector behavior changed. Local homelab checkouts were
older than remote main; repository findings below use remote commit references.

## Evidence checked

| Surface | Reference |
| --- | --- |
| Nautobot models, job singleton support, and connection settings | Core v3.2.4 |
| Native sync records, default flags, metadata initialization, and ORM writes | SSoT v4.6.1 |
| Address collector, labels, opt-in flag, and netclass behavior | node_exporter v1.12.1 |
| Query/sample timestamps | Official Prometheus query-function documentation |
| Nautobot deployment dependencies, network policy, and image build | Deployment-owned configuration |
| Monitoring chart, node labels, tolerations, and scrape selectors | Deployment-owned configuration |
| Existing connector ownership and missing-destination behavior | Deployment-owned connector configuration |

## Framework and reporting findings

The approved native field contract limits Interface updates to source-owned MAC,
MTU, and lifecycle status, and IPAddress updates to source-owned mask length and
lifecycle status. Creation uses native `Other` for an eligible Interface when type
evidence is insufficient and native `Host` for IPAddresses, without claiming DHCP
or SLAAC detection. Preserve administrator-selected types and non-owned fields;
missing optional observations do not erase values. Source-owned observed facts
have no Nautobot override: direct edits are drift reconciled by the next eligible
apply, and changes must originate at the source. This is connector policy, not
native UI/API edit prevention. Lifecycle status retains its separate administrator
protections. Interface eligibility uses explicit per-Device-binding
`interface_include` and `interface_exclude` glob lists: exclusions win, included
observations remain subject to other checks, and unmatched names are held.
This is connector-defined scope policy, not a native SSoT feature or inferred
interface lifetime. Rule changes preserve affected inventory and reset absence
confirmation. Exact type-evidence mappings and lifecycle-change bookkeeping
are specified in the design's resolved implementation contracts.

### R1 — Medium: observation and baseline requirements implied a new subsystem

The design required separate observation bookkeeping and a last-good coverage
baseline while also requiring native SSoT mechanisms and no additional models.
SSoT provides Sync, SyncLogEntry, JobResult integration, diffs, summaries, logs,
and optional ObjectMetadata. It does not automatically create a Prometheus
observation ledger or per-target coverage baseline.

**Disposition: fixed in the design and exporter survey.** A capability table
separates native support from connector logic. Native reporting and supported
metadata are the default. A separate observation model, history UI, or mandatory
baseline database is excluded. Additional persistent state requires separate
justification and approval.

Evidence: [native history models](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/models.py).

### R2 — High: transactional wording did not establish rollback behavior

SSoT initializes DiffSync with CONTINUE_ON_FAILURE. Its generic execution calls
sync_to; the inspected job code does not establish the promised all-or-nothing
inventory transaction. Wrapping all reporting in that transaction can also lose
the failure evidence on rollback. Singleton execution is not a cross-integration
ownership lock.

**Disposition: resolved by the approved roll-forward policy.** Retain successful
writes, report failures accurately, hold dependent writes whose prerequisites
failed, and reconcile through a fresh comparison on a later run. Recheck
ownership and test exceptions, reported failures, and retries without duplicates.
Whole-run rollback would require additional implementation beyond the inspected
default and is outside this design. No new transaction setting is specified.
This is a design resolution, not a claim of runtime verification.

Partial collection has an explicit failed-job outcome: if a required in-scope
target cannot be collected or validated, or an attempted write fails, the native
JobResult must report failure while retaining successful writes. Continue safe,
independent work and retry through a fresh comparison. Intentional exclusions,
missing optional observations, and pending absence confirmation alone do not
fail the job. This is connector policy; native SSoT does not determine source
coverage automatically. Verify the final job status, including when DiffSync
reports a write failure without raising an exception.

Recovery from stale metrics or collection failure is automatic on the next run
once fresh evidence passes the normal eligibility checks. No acknowledgment or
unlock step is required. Preserve the failed run's history, recheck all bindings
and ownership, and restart absence confirmation after collection failure. Fresh
metrics alone do not resolve unrelated identity or ownership holds.

Evidence: [job defaults and execution](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/jobs/base.py),
[native model operations](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/contrib/model.py).

### R3 — High: automatic metadata initialization can write during dry-run

SSoT's metadata helper runs before its dry-run apply check. It can create a
MetadataType and add content types. That conflicts with schema provisioning
through deployment CI and a preview that writes only run history/artifacts.
Also, last-sync metadata is updated on create/update, not every unchanged sample.

**Disposition: fixed in the contract; implementation verification required.**
Pre-provision and validate native metadata definitions, make preview initialization
read-only, and test for unchanged metadata/schema before and after preview.
Do not describe native last-sync metadata as last-seen evidence.

Evidence: [call ordering](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/jobs/base.py),
[metadata initialization](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/contrib/adapter.py).

## Inventory and lifecycle findings

### R4 — High: reversible lifecycle is not available uniformly across the graph

Interface and IPAddress support Status; IPAddressToInterface has neither a
Status/enabled field nor ObjectMetadata association. An IP can move from one
interface to another while remaining present. Archiving either endpoint is not
equivalent to archiving only the old assignment. The default NautobotModel delete
method physically deletes the object; it does not archive it.

**Disposition: assignment lifecycle resolved by the approved deletion policy.**
Remove obsolete owned assignment rows through native DiffSync deletion and
record their endpoint identities in SSoT history; retain Interface and IPAddress
records. Entity archive/reactivate previews show updates; assignment removals
show actual deletes. Returning assignments can be recreated between the same
endpoints. No custom link-archival model is needed. Assignment ownership uses
assignment UUID provenance on the Interface's ObjectMetadata; endpoint ownership
alone is not link ownership. ObjectMetadata is unavailable on the link model.

Evidence: [assignment model](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/ipam/models.py),
[delete operation](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/contrib/model.py).

### R5 — High: disappearance and collection gaps were not operationally distinguishable

The design required automatic archival on established absence but also said an
absent metric was never evidence of absence. Prometheus API success and up=1 do
not prove that every required collector ran or that filters retained all objects.
An empty address result can mean no addresses, disabled collection, or filtering.

**Disposition: practical assignment-removal policy and timing approved.**
An absent metric *alone* is insufficient. Require relevant collector capabilities,
health, freshness, and known scope before lifecycle changes. Preserve affected
inventory on reported failures or detected incomplete collection; independent
eligible targets may continue. Report unknown causes honestly. Automatic removal
of owned assignments requires fresh, successful collection, known unchanged
scope, and absence in at least three distinct successful scrapes spanning at
least 60 minutes. Failure or scope change restarts confirmation; reappearance
cancels removal. Re-reading a scrape cannot advance confirmation. The importer
retains inventory and assignments for known intentional scope exclusions: report
the excluded records without starting a disappearance timer. An unknown cause
is reported as insufficient evidence, not a known exclusion. Scope uses the
approved unfiltered-inventory collection contract: owning deployment CI verifies
host visibility, enabled collectors and address-info, and preservation of required
metrics and labels. Exclusions are applied in the connector. CI must check
deployed settings, not only rendered configuration. No exporter-direct access,
configuration-discovery service, or synchronized upstream-filter schema is added.
This contract trusts CI-managed configuration; an unmanaged upstream filter change
can evade runtime detection. Freshness and collector-success checks remain
required and do not eliminate the accepted silent address-read risk.
Unresolved coverage conditions must also be visible as persistent source-specific
ObjectMetadata, not only in historical run logs. The approved native viewing
surfaces are the object's Metadata tab and Extensibility's Object Metadata page;
the visible information is import source, coverage, reason, and supporting job
link. The design specifies a connector-defined JSON MetadataType representation.
Runs must check previously owned records left outside current bindings. Apply
maintains coverage metadata without changing inventory or ownership; dry-run
only reports proposed changes. Clear the condition when eligible coverage
returns. No additional observation database or custom dashboard is required.
Administrators may remove obsolete links earlier; deletion does not permanently suppress future
source observations. Interface and IPAddress inactivation use the same
60-minute/three-scrape confirmation and reset rules. Entity-absence evidence
is checked separately: an address still in use elsewhere cannot be
inactivated merely because one assignment disappears.
Interface-absence semantics are approved through concrete scenarios: deleted
persistent virtual interfaces and removed adapters qualify only with successful
enumeration and confirmation. Administratively disabled or link-down interfaces
remain present when enumerated; host/exporter/collector failures preserve
inventory. Driver removal and renames can remove a source identity without
proving physical retirement. The selected Interface lifecycle is native
`Active` on creation, `Decommissioning` after eligible confirmed disappearance,
and `Active` on return only when the importer set `Decommissioning` and no
administrator override intervened. Administrator-selected states are preserved;
ownership metadata references native ObjectChange history to detect later
administrator status changes; missing history holds lifecycle writes.
Link-down can still be reported through another NIC or route and does not imply
absence. The approved IPAddress lifecycle uses native `Active` on creation,
`Deprecated` after eligible disappearance confirmation, and `Active` on return
only when the importer set `Deprecated` and no administrator override intervened.
Addresses still used by another assignment cannot be deprecated. Preserve
administrator-selected statuses, including `Reserved` and `Deprecated`, and
retain entity records. These are inventory lifecycle mappings to default
Nautobot statuses, not operational-state or IPv6-lifetime mappings. The connector
implements the transition policy; the Status labels do not provide it themselves.
Any query response containing warnings holds all changes dependent on that
result, including disappearance confirmation. Independent warning-free query
results remain usable. No harmless-warning allowlist is part of this release.

The inspected sysfs netclass path propagates enumeration/per-interface read
errors, supporting interface absence checks within verified scope. Address
collection has a concrete gap: `getAddrsInfo()` discards `Addrs()` errors and
skips parse failures, while netdev Update can still return success. Consequently,
even fresh scrape and collector-success metrics cannot always distinguish an
absent address from a silently omitted one. Repeated successful scrapes do not
eliminate that ambiguity. The confidence-based assignment policy explicitly
accepts the risk of incorrect link removal from repeated silent errors while
preserving endpoint records and native history. It does not require an upstream
fix or introduce a custom collector. The 60-minute window reduces transient
omission risk; it does not eliminate undetectable repeated source errors.

Evidence: [netdev address collection](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/netdev_common.go),
[netclass enumeration](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/netclass_linux.go),
and [collector-success reporting](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/collector.go).

### R6 — Medium: a single namespace cannot disambiguate every host address

Multiple bound hosts can report 127.0.0.1 or repeated IPv6 link-local addresses.
Matching by address in one Namespace can conflate distinct host-local facts.
Creating multiple records without respecting IPAM uniqueness is not an escape.

**Disposition: host-local and link-local exclusions approved; cross-Device address collisions held.**
The first release excludes `127.0.0.0/8` and `::1` address records and assignments,
retaining eligible loopback Interfaces and eligible non-host-local addresses on
them. This is connector filtering policy using native Nautobot inventory models;
it does not require per-host Namespaces. Previously owned excluded records are
preserved and reported under the scope-exclusion policy. Service bindings on
localhost are an explicit trigger to revisit the boundary in a future service
inventory design; IPAddress records alone do not model service dependencies.

The first release also excludes `169.254.0.0/16` and `fe80::/10` address records
and assignments, with eligible Interfaces retained and previously owned excluded
records preserved and reported. This defers scope modeling rather than declaring
link-local use absent: the [live homelab check](2026-09-22-link-local-usage.md)
confirmed NodeLocal DNS service traffic on `169.254.20.10` and IPv6 link-local
neighbor entries on the operator's Mac.

Do not silently merge, duplicate, or create new Namespaces for other overlapping
address scopes. Until an approved mapping exists, hold ambiguous address records
while allowing eligible interface inventory.

Evidence: [Nautobot IPAM model and constraints](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/ipam/models.py).

## Collection and homelab findings

### R7 — Medium: freshness needed an executable evidence path

A common query time is not an atomic observation. The API result timestamp or a
newly evaluated aggregate cannot establish the freshness of underlying source
facts. A fresh scrape of a caching exporter does not prove a fresh upstream read.

**Disposition: clarified in the design.** Use timestamp evidence on raw selectors
before aggregation and retain relevant input freshness. Distinguish scrape time
from source collection time where available; do not promise evidence the source
does not expose. Native SSoT sync timestamps do not substitute for either.
The freshness limit is three times the relevant target's scrape interval and
does not delay applying eligible fresh facts. Retrieve `scrapeInterval` through
the standard Targets API; missing/ambiguous matches or unavailable/invalid
intervals hold affected changes without a manual fallback. Target URLs are not
contacted. Sync scheduling controls import latency separately from
freshness rejection and the approved 60-minute assignment-removal window.

Evidence: [Prometheus timestamp semantics](https://prometheus.io/docs/prometheus/latest/querying/functions/#timestamp).
The [Targets API](https://prometheus.io/docs/prometheus/latest/querying/api/#targets)
documents per-target scrape intervals; live availability remains a deployment check.

### R8 — High for deployment: address and fleet coverage are not ready prerequisites

The inspected monitoring configuration uses kube-prometheus-stack 89.2.4 and
does not set collector.netdev.address-info. The pinned node-exporter subchart
defaults do not enable it either. The configuration intentionally excludes the
resource-constrained light nodes and does not establish scrape coverage for all
non-cluster hosts. The deployment pins Nautobot 3.2.4 and SSoT 4.6.1, matching the
design target, but this does not establish live pod versions or connectivity.

**Disposition: documented as deployment prerequisites.** Comprehensive fleet
collection requires verified scrape coverage and address metrics; a bounded
import from verified targets does not demonstrate full fleet coverage. These
prerequisites do not fix the upstream address-error signaling gap in R5.
Do not widen exposure or override constrained-node policy. Verify worker access
to the internal Prometheus service and actual metrics after the owning CI changes.

Evidence: the deployment-owned monitoring configuration and Nautobot dependency
lock, plus the public
[exporter chart defaults](https://github.com/prometheus-community/helm-charts/blob/prometheus-node-exporter-4.56.3/charts/prometheus-node-exporter/values.yaml).

### R9 — Medium: native provenance is not a universal ownership policy

The configured UniFi connector uses its own ownership tag, refuses adoption of
untagged matches, and sets SKIP_UNMATCHED_DST. It does not acquire this proposed
connector's ownership or archive policy merely because both use SSoT. Its
assignment ownership is inferred from both endpoints, whereas this design
requires explicit evidence for the link. These are distinct integration policies.

**Disposition: clarified in the design.** Recognize existing ownership evidence,
hold unknown or conflicting records, and keep other connectors unchanged. Do not
require sibling imports or metadata conversion. A shared ownership contract or
lifecycle change belongs to separately approved work, not this app.

Evidence: deployment-owned connector configuration reviewed at the ownership
boundary.

## Verification and remaining work

Documentation checks cover whitespace, balanced fenced blocks, local links, and
removal of contradictory observation-store/baseline requirements. Public-source
checks establish available fields and call order; they do not prove runtime
transaction behavior, collector coverage, or this app's correctness.

The resolved implementation contracts are recorded in the design. Roll-forward
recovery and assignment deletion use the native SSoT workflow. Address-absence
evidence and assignment ownership do not authorize a custom subsystem.
