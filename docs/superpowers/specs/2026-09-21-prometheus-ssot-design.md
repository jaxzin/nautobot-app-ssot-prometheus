# Prometheus SSoT app design — exporter-specific integrations

Status: implementation contract for an app to be built, not documentation of an
installed app. Connector-defined policies and schemas are specified below;
native framework support is identified separately. Automated recommendations
are listed in the [decision review](../../research/2026-09-22-automated-decisions.md).

## Audience and how to use this design

This design guides Nautobot developers implementing the Prometheus SSoT app.
It defines the first deliverable, scope, operator inputs, data flow, failure
rules, and acceptance criteria.
External references provide library documentation, evidence, and task tracking.

Start with the purpose and operator interface, then read the collection and
write rules and [resolved contracts](#resolved-implementation-contracts).
Internal module names, data structures, and test organization are
implementation choices unless they change the behavior specified here.

### Terms used here

| Term | Meaning in this design |
| --- | --- |
| Exporter | A service that exposes observations about a system as Prometheus metrics. It does not write to Nautobot |
| Prometheus target | A monitored endpoint identified by labels on collected metrics. The app uses those labels to select data; it never contacts the endpoint |
| Exporter integration / adapter | The app code that understands one exporter's metric meanings and turns them into proposed Nautobot changes |
| SSoT / DiffSync | Nautobot's Single Source of Truth app and its comparison machinery, used to load source and destination records, show differences, and apply eligible changes |
| ExternalIntegration / SecretsGroup | Native Nautobot records used here to configure the Prometheus connection and reference its credentials |
| Binding | An operator-supplied, explicit association between one existing Nautobot Device and one logical host target in Prometheus |
| Namespace / Prefix | Existing Nautobot IPAM records that determine where observed addresses belong. The app does not create them |
| Observation | Evidence reported by a source and interpreted by the connector. Not a native SSoT model or an inventory entity; report it through the framework's supported mechanisms |
| ObjectMetadata | Information about Nautobot data, such as source ownership and bindings. Not an alternative inventory model or a reason to put observation staleness on an entity |
| Archived / inactive | A reversible inventory lifecycle state, not deletion or OS link-down. Importer-managed Interfaces use Active → Decommissioning → Active; IPAddresses use Active → Deprecated → Active. Both preserve ownership boundaries and administrator overrides |
| Source-owned | A record or field explicitly recorded as managed by this integration. Matching names or values do not establish ownership |
| Held | Excluded from an inventory write because evidence, prerequisites, or ownership are insufficient; reported for review while last-good inventory is retained |

## Purpose

Import inventory from explicitly supported exporter schemas through the standard
Prometheus HTTP API into Nautobot Single Source of Truth (SSoT). The first
deliverable supports **node_exporter interface and IP facts only**. Each other
exporter is an independent follow-up, not a dependency of this deliverable.
Prometheus performs scraping and collection; the app interprets retrieved metrics
using an exporter-specific mapping. It does not infer inventory semantics from
arbitrary metric names. Operators review changes through standard SSoT jobs.
The app does not install exporters, SSH into hosts, configure monitoring, or
provision source systems.

The project repository is `jaxzin/nautobot-app-ssot-prometheus`. Its Python
package is `nautobot_ssot_prometheus`. Deliver an installable Nautobot app with
native app registration, configuration, and SSoT jobs. Keep the Prometheus client,
exporter interpretation, and Nautobot writes separate. The app must not import
another homelab connector or require its installation. The repository contains
the package, dependency metadata, tests, CI, and developer/operator documentation;
the internal directory layout is not an external contract.
Publication and an open-source license are separate decisions; this work does
not publish the private repository.

One installable app contains separately enabled, encapsulated exporter
integrations and native SSoT jobs. Each integration lives in its own subpackage
inside this repository. Exporter-specific job names identify the supported
source. The shared release contains only the node_exporter integration initially.
These internal boundaries support adding the nine follow-ups without entangling
their implementations. Independent distribution and external extension loading
are not part of the initial deliverable.

The initial native-record write scope is Interfaces, IP addresses, and their
assignments on explicitly bound Devices, plus source ownership metadata.
Use native SSoT run history, logs, and supported ObjectMetadata to report
collection evidence separately from inventory fields. Do not build a parallel
observation database or inventory reconciliation engine.
Devices, Namespaces, and containing Prefixes must already exist. Do not create
devices, infer cables or topology, or change source systems. Reconcile entity
absence through reversible archival/inactivation and reactivation, not
delete/recreate. Remove obsolete, source-owned IP-to-interface assignments
through native DiffSync deletion and retain their removal in SSoT history;
preserve the Interface and IPAddress records.
Broader host/component inventory and other exporters are separate deliverables.
Their research is optional reading, not a prerequisite for the first connector.

## Data flow

```mermaid
flowchart TD
    exporters["Exporter endpoints"] -->|"scraped by"| prometheus["Configured Prometheus server"]
    prometheus -->|"standard Prometheus query and Targets APIs"| client["Shared query client"]
    subgraph app["nautobot-ssot-prometheus"]
        client --> adapter["Exporter adapter"] --> sync["SSoT diff/apply"]
    end
    sync --> inventory["Native Nautobot inventory and ownership"]
    sync --> history["Native SSoT Sync / SyncLogEntry and JobResult"]
    sync --> metadata["Supported native ObjectMetadata"]
```

The app has one source-data access boundary: the configured Prometheus endpoint.
Exporter deployment, scrape scheduling, and storage remain outside that boundary.

## First-release record graph

This is the part of Nautobot's record graph used by the node_exporter integration,
not Nautobot's entire schema. `[E]` means an existing prerequisite the import does
not create or alter. `[W]` means the import may create or update an eligible,
source-owned record within the write rules below. Only obsolete, source-owned
IPAddressToInterface links may be deleted; endpoint deletion is not authorized.

```mermaid
flowchart TD
    device["Device [E]"] -->|"1 to 0..many"| interface["Interface [W]"]
    namespace["Namespace [E]"] -->|"1 to 0..many"| prefix["Prefix [E]"]
    prefix -->|"1 parent to 0..many addresses"| ip["IPAddress [W]"]
    interface -->|"1 to 0..many assignments"| assignment["IPAddressToInterface [W]"]
    ip -->|"1 to 0..many assignments"| assignment
```

Each assignment links exactly one Interface and one IPAddress. Several addresses
can belong to one Interface; Nautobot also supports assigning an address to
several Interfaces. Verified same-integration observations can establish shared
addressing; foreign ownership remains a boundary. An IPAddress derives its
Namespace from its parent Prefix, not from a separate stored Namespace link.
See the [IP address model](https://docs.nautobot.com/projects/core/en/stable/user-guide/core-data-model/ipam/ipaddress/)
and [target-version assignment model](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/ipam/models.py).

| Record or connection | First-release responsibility |
| --- | --- |
| Device and its existing dependencies | Deployment supplies the Device; the binding selects it. The import does not create its Location, DeviceType, or other prerequisites |
| Namespace and containing Prefix | Deployment supplies these. Address creation uses their existing IPAM scope |
| Interface and its Device link | Import may create a persistent Interface under its bound Device or update allowed fields on one it owns |
| IPAddress and its parent Prefix | Import may create an eligible address or update allowed fields on one it owns; it does not provision or rearrange Prefixes |
| IPAddressToInterface | Import may create verified assignments and delete obsolete source-owned assignments with native SSoT history, preserving both endpoints. VMInterface assignments are outside this release |

Required create-time values follow the [native field contract](#native-field-contract).
Applicable Status records are prerequisites: Interface lifecycle uses Active and
Decommissioning; IPAddress lifecycle uses Active and Deprecated. The importer
does not create Status definitions.
Device primary-IP selection, cables, VLAN membership, bond membership, and bridge
membership are not additional writable edges in this release.

### Configuration and data-management records

These records support the import; they do not describe more physical equipment.

```mermaid
flowchart TD
    integration["ExternalIntegration [E]"] -->|"optional credential reference"| secrets["SecretsGroup [E]"]
    binding["node_exporter binding [E]"] -.->|"integration_id in binding value"| integration
    binding -->|"attached through ObjectMetadata"| device["Device [E]"]
    binding -.->|"namespace_id in binding value"| namespace["Namespace [E]"]
    types["MetadataType definitions [E]"] -->|"define"| metadata["ObjectMetadata [W]: source, ownership, and import coverage"]
    metadata -->|"attached to eligible records"| records["Device / Interface / IPAddress"]
```

The binding is a native ObjectMetadata record, not a new model. Its UUID values
are explicit references validated by the connector, not database foreign keys.
Deployment supplies bindings, connection records, credentials, and the approved
metadata definitions before a run. The importer does not rewrite its bindings.
Use native sync history and supported ObjectMetadata, including persistent
source-specific import coverage, rather than introducing a
`node_exporter observation` model or ledger. An
ObjectMetadata association is separate from an object's core inventory fields;
association with an entity does not violate the inventory/evidence boundary.
The coverage fields and native viewing surfaces are specified under
[Persistent import coverage](#persistent-import-coverage). Their concrete
MetadataType representation follows the resolved bookkeeping contract below.
Additional persistent bookkeeping beyond this coverage requirement needs a
demonstrated gap in native facilities and a separate schema decision.

In Nautobot 3.2.4, `IPAddressToInterface` explicitly disables ObjectMetadata
association. Do not attach ownership metadata directly to that assignment
model. Track assignment UUID provenance on its Interface as specified below;
endpoint ownership alone is not proof of link ownership. This is a known schema
constraint, not permission to bypass ownership.
The assignment also has no native Status or enabled field. Remove an obsolete,
source-owned assignment through a normal DiffSync delete operation, not a custom
link-archival model. Record its endpoint identities in native sync history so
the removal remains understandable after the linking row is gone. Archiving an
endpoint alone does not remove the assignment or establish that it is obsolete.
Do not enable blanket automatic ObjectMetadata writes for this unsupported model.

The graph is not a job scheduler. Required parent records must exist before a
child is created; a separate linking record requires both endpoints. Not every
relationship requires one endpoint to be created before the other. The adapter
owns that ordering within its job, as specified under
[Create records before linking them](#create-records-before-linking-them).

## Repository boundaries

| Owner | Responsibility |
| --- | --- |
| Reusable app | Prometheus client, metric projection, bindings, DiffSync adapters, SSoT job, tests |
| Nautobot deployment repository | Pinned app revision, image build, environment-specific bindings, source access, scheduled execution |
| Cluster repository | Cluster exporters, Prometheus scraping, in-cluster connectivity |
| Host repositories | Exporter installation and configuration on non-cluster hosts |
| Repository provisioning | One-time private GitHub repository creation through CI; not application runtime behavior |

Keep deployment-specific names, addresses, secrets, and bindings out of the
reusable app. Inject connection settings through ExternalIntegration and
SecretsGroup, and device mappings through bindings. The app reads credentials
through Nautobot; it does not provision secrets or policies. The homelab's secret
store and deployment rules are described under [Deployment responsibilities](#deployment-responsibilities).

## Operator interface

Register one native SSoT data-source job per enabled exporter, in the
same installable app. The first is **node_exporter to Nautobot (via Prometheus)**.
Its `integration` input selects a native ExternalIntegration. The standard SSoT
`dryrun` input defaults to `true`. An apply uses `dryrun=false`. Use Nautobot's
native singleton job option. Apply uses roll-forward recovery: retain successful
writes, report failures, and reconcile remaining eligible changes in later runs.
There is no whole-run rollback.
Each exporter has separate SSoT history,
preview, schedule and failure reporting. No combined all-exporters job is needed.
Dry-run computes proposed changes and review results without changing inventory,
ownership, or inventory metadata. Producing normal job logs and
review artifacts is allowed. Apply commits eligible changes; it is not permission
to adopt conflicting records or bypass a hold.

Use native app configuration to enable supported integrations.
The initial setting is `enable_node_exporter`,
default `false`; enabling it registers the job but does not schedule or run it:

```python
PLUGINS_CONFIG = {
    "nautobot_ssot_prometheus": {
        "enable_node_exporter": True,
    },
}
```

Future releases can supply settings such as `enable_smartctl`, after the relevant
integration exists. An unknown integration setting is a configuration error,
not a request to automatically interpret a new metric family. Enabling the app
and scheduling its jobs are deployment responsibilities, not source discovery.

ExternalIntegration supplies the Prometheus base URL, timeout, and optional
SecretsGroup. Credentials never appear in job inputs, metadata, artifacts, or
logs. Use read-only requests to the Prometheus query and Targets APIs. Preserve TLS
verification; do not follow redirects or use ambient proxy credentials.
ExternalIntegration stores connection settings; it is not a Prometheus client.
The connector must validate and honor supported native settings, including the
CA file where configured. It must reject incompatible TLS settings rather than
silently ignoring them. Supported connection configuration is specified below.
An unauthenticated internal HTTP endpoint is supported only where the deployment
has explicitly selected that endpoint. Do not expose Prometheus externally.

The app uses standard `/api/v1/query` requests and PromQL with explicit evaluation
times, plus `GET /api/v1/targets?state=active` to obtain each bound target's
`scrapeInterval`. The Targets API is a required read-only capability, not an
optional diagnostic endpoint. It has no dependency on Prometheus storage layout, database drivers,
remote-storage implementation, disk files, or a storage-vendor API. No raw
remote-read protocol is required. A backing-store change that preserves the
required query and Targets APIs and metric semantics requires no adapter change.

The app must never request exporter `/metrics` endpoints, contact the monitored
systems as a fallback, use Kubernetes exec/proxy to collect data at runtime, or
read Prometheus configuration/admin endpoints. Target address labels are opaque
selectors, not network destinations for the SSoT client. All source-data requests
stay at the configured Prometheus API endpoint. Never follow `scrapeUrl` or
`globalUrl` values returned by the Targets API. Keep only the fields needed for
target matching and interval validation; do not log raw discovery responses.
Other diagnostic APIs cannot become a hidden dependency on exporter access or
Prometheus internals.

Use the source-specific metadata type **node_exporter binding**. Attach it to an existing
Device with object-wide scope and these fields:

```json
{
  "integration_id": "11111111-1111-4111-8111-111111111111",
  "target_labels": {
    "job": "node-exporter",
    "instance": "192.0.2.10:9100"
  },
  "namespace_id": "22222222-2222-4222-8222-222222222222",
  "interface_include": ["eth*", "en*", "lo", "br0"],
  "interface_exclude": ["veth*"]
}
```

The integration and namespace identifiers are native Nautobot UUIDs.
`target_labels` is a nonempty map of exact Prometheus label matches, not PromQL.
The example address is documentation-only. For node_exporter, a binding must
select exactly one active scrape target, and that target must belong to exactly
one bound Device. Zero or multiple matches hold the binding. Do not merge replicas,
strip replica labels to deduplicate, or choose the first match. Narrow the selector
to the intended target. Escape label values when constructing queries.
Other exporters define their own parent scope and binding semantics; they must
not inherit this target-to-Device cardinality automatically. Exporter-specific
metadata types allow separate bindings on the same parent object.

Labels select an operator-verified target; they do not establish identity by
hostname, address, or MAC inference. If a selected target changes identity, its
binding requires review. Do not silently rematch it to another Device.
Deployment CI verifies the host-to-target association and must invalidate or
revalidate bindings when replacing a host. The connector has no immutable-host
identity detector: standard interface metrics and a matching label selector do
not prove physical identity. An undeclared replacement reusing the target labels
can evade detection; do not invent a custom identity collector to conceal this
limitation.

### Interface selection policy

Each Device binding supplies `interface_include` and `interface_exclude` lists
of interface-name glob patterns. These are connector-defined fields inside the
native binding metadata, not built-in Nautobot or SSoT fields. Evaluate the
observed interface name within its already verified Device binding:

Both lists are required and contain nonempty strings. Use case-sensitive,
whole-name matching with Python `fnmatchcase` semantics (`*`, `?`, and character
classes), not regular expressions or PromQL. An empty include list selects
nothing; an empty exclude list excludes nothing. Missing or incorrectly typed
lists fail binding validation. There is no implicit include-all default.

| Pattern result | Import behavior |
| --- | --- |
| Matches an exclusion, including when an inclusion also matches | Exclude from import; exclusion wins |
| Matches an inclusion and no exclusion | Eligible for the remaining source, ownership, and field checks |
| Matches neither | Hold for review; do not create inventory or silently discard the observation |

For the binding example, observed `eth1` is eligible, `veth123` is excluded, and
an unexpected `br1` is held. Patterns select observations; they never create an
interface merely because its name is listed. Declare intended long-lived NICs,
radios, VLANs, bonds, bridges, loopbacks, and tunnels through deployment-owned
bindings. Do not hardcode homelab interface conventions in the reusable app.

This policy establishes inventory scope, not proof of interface lifetime or
physical media type. Node_exporter's netclass metrics expose interface facts,
and optional ethtool metrics add driver and bus information; neither provides a
universal persistent-versus-temporary classification. Do not infer persistence
from an observation's age or present a name pattern as source evidence.

Changing these rules is a scope change. Preserve previously owned records and
assignments that are excluded or unresolved, report the supported coverage
condition, and reset affected absence confirmation. An unmatched interface is
unresolved, not an intentional exclusion. The normal disappearance rules apply
only within unchanged, eligible scope. Observed facts remain source-authoritative.

Evidence: [netclass metrics](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/netclass_linux.go)
and [ethtool metrics](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/ethtool_linux.go).

### Preconditions for a run

The deployment supplies an enabled integration, a reachable Prometheus connection,
and operator-verified Device bindings. Each binding names an existing Namespace;
every Namespace referenced by its optional `address_scopes` must also exist.
Each imported address needs an existing containing Prefix in its resolved Namespace.
Prometheus must already collect the required metrics and preserve the labels
used by the binding. The source system's credentials are not needed by this app.

Missing binding or ownership evidence does not trigger automatic discovery or
adoption. Missing Prefixes do not trigger IPAM provisioning. Report the affected
records as held and leave their prerequisites to the owning deployment/operator.

## Collection and inventory behavior

Query the existing Prometheus server, not each exporter. Load query results at
a common evaluation time before applying inventory changes. This is not
an atomic snapshot of the monitored systems. Preserve evidence of underlying
sample freshness through joins and transformations; a fresh query or aggregate
must not hide old contributing observations. Hold affected writes when required
freshness evidence is missing or insufficient. Derive the maximum accepted
sample age as three times the relevant target's configured scrape interval,
not an arbitrary fixed number of minutes. For example, a 30-second interval
permits samples up to 90 seconds old. Obtain the interval from the configured
Prometheus server's Targets API for the active target matched by the binding's
labels. Require an unambiguous match and a valid positive `scrapeInterval`.
If the API is unavailable, the target match is missing or ambiguous, or the
interval is absent or invalid, hold the affected inventory changes and report
the prerequisite failure. Do not guess an interval, infer it from sample gaps,
or fall back to a manually configured interval. Unaffected, validated targets
may continue. These target matches locate collection settings, not new Devices.
See the [Targets API](https://prometheus.io/docs/prometheus/latest/querying/api/#targets).

The freshness limit is an upper bound on evidence age, not an intentional wait
before import. Apply eligible fresh facts during the current sync run. Scrape
cadence, sync scheduling, and execution time determine update latency; choosing
a freshness limit does not choose a sync schedule. This connector reconciles
observed inventory state, not a lossless stream of every intermediate change.
The 60-minute assignment-removal confirmation is a separate rule. A freshness
allowance never overrides a reported collection failure.

For raw metric selectors, obtain sample-time evidence with PromQL `timestamp()`
at the same evaluation time. Its returned value is the selected sample's time;
the API result timestamp is not proof of a fresh scrape. Preserve the relevant
input timestamps before aggregation rather than applying `timestamp()` only to
a derived result. A scrape of cached exporter data proves scrape freshness, not
the freshness of the upstream system; use source collection timestamps where
available and report the limitation otherwise.
Use only allowlisted inventory metrics and labels; do not import traffic
counters, process data, raw scrape configuration, or arbitrary telemetry.

Use three implementation boundaries: a shared Prometheus query client, an
exporter-specific source adapter, and native Nautobot/DiffSync projection.
Reuse SSoT's model/adapter/job machinery rather than writing a new sync engine.
Keep shared ownership/freshness checks reusable without assuming that every
source emits Interfaces. No public third-party plugin SDK, arbitrary YAML
mapping language, or dynamic code-loading configuration is required.

### Native framework support and connector responsibilities

The reference versions are Nautobot 3.2.4 and SSoT 4.6.1. These distinctions
describe their inspected interfaces, not a claim that this app is implemented.

| Requirement | Native mechanism | Connector responsibility |
| --- | --- | --- |
| Source loading, comparison, preview, and apply | SSoT DataSource jobs and DiffSync adapters/models | Define exporter queries, identities, eligible fields, and mappings |
| Run results, diffs, summaries, and failures | JobResult, Sync, and SyncLogEntry | Report source-specific coverage and holds through these facilities and the approved job artifact |
| Source sync provenance | Optional ObjectMetadata support in NautobotAdapter/NautobotModel | Configure supported metadata and distinguish provenance from ownership authority |
| Prometheus freshness and completeness | Query and Targets API results and native job logging; no built-in freshness engine | Match target intervals, evaluate sample evidence, warnings, collector health, and expected result shape |
| Ownership and lifecycle | Native inventory models, statuses where supported, and normal DiffSync updates/deletes | Enforce first-owner-wins, entity archive/reactivate mappings, and removal of obsolete owned assignments |

The built-in metadata timestamp is written when an object is created or updated.
It is not a per-scrape last-seen timestamp and does not prove a source observation
was recent. SSoT can record unchanged synchronization events; those timestamps
likewise identify a sync attempt, not when Prometheus collected a sample.
Neither provenance metadata nor record matching automatically arbitrates
ownership across integrations or fuses competing datasets.

Do not add a separate observation model, history UI, persistent query cache, or
generic reconciliation engine. Reuse native logs, history, supported metadata,
and job file output. Additional state requires a concrete requirement that
these mechanisms cannot satisfy, plus explicit approval; it is not a prerequisite
introduced by the word "observation" in this design.

SSoT 4.6.1 initializes automatic metadata before its dry-run apply check. With
metadata enabled, its helper can create a MetadataType or add content types.
Pre-provision the required definitions through deployment CI and ensure metadata
initialization is read-only during preview. Missing definitions must yield an
actionable prerequisite failure, not a dry-run schema write.

SSoT's default DiffSync flags include CONTINUE_ON_FAILURE; its generic execution
does not provide a whole-run inventory transaction. Use roll-forward recovery:
retain successful writes, report failed writes accurately in native history,
and let a later run compare current state and retry eligible changes.
Dependent links must not be written when their required endpoints failed.
An unrecoverable error may stop a run without undoing its completed writes.
Retries load fresh source and destination state rather than replaying an old
diff, and must not duplicate records or overwrite another owner's changes.
Test both raised exceptions and reported unsuccessful writes. This is a
non-atomic apply policy, not permission to treat failed or incomplete collection
as authoritative absence. Whole-run rollback machinery is outside this design;
it is additional implementation, not a native job setting.

The default NautobotModel delete operation deletes the database object. It is
not an archival hook. Model archival/reactivation as approved inventory-field
updates in the normal diff; preview and apply must describe the same action.
Never present a delete diff while silently turning it into an archive during apply.
Obsolete source-owned assignments are different: show and perform actual link
deletions through native DiffSync, preserving the endpoint records and recording
the action in SSoT history. History is an audit trail, not an automatic undo;
if the assignment returns, recreate the link to the same endpoint records.

A new exporter integration owns its queries, supported metric versions, parsing,
identity/binding rules, required and optional capabilities, units, target model
mappings, and focused tests. Simple differences can be internal mapping tables;
joins, one-to-many relationships or new native object types can require adapter
code. The shared transport and existing integrations should not need rewriting.
An integration need not introduce a new class for every dataset. Reuse common
query/result handling and native model machinery where definitions suffice.

### Encapsulated integrations inside this repository

Treat each integration as an internally packaged extension, not a set of
exporter-specific branches scattered throughout the app. Keep the initial
implementation in `nautobot_ssot_prometheus/integrations/node_exporter/`.
Future integrations get sibling subpackages when their deliverables are built;
do not create nine empty implementations or speculative abstractions now.

| Location | Owns |
| --- | --- |
| `nautobot_ssot_prometheus/integrations/<source>/` | That source's queries and named datasets, parsing, bindings, field ownership policy, source and destination adapters, record graph, native SSoT job, and source-specific configuration validation |
| `nautobot_ssot_prometheus/_shared/` | Prometheus transport and result handling, evaluation-time context, and genuinely reusable validation/reporting helpers; no exporter-specific metric names or record graphs |
| App configuration and job registration | Explicitly enable and register the bundled integrations; assemble shared services and supply them to the integrations |
| `tests/integrations/<source>/` and shared tests | Source-specific fixtures and mapping/behavior tests kept together; separate tests for common transport and reusable helpers |
| `docs/integrations/<source>/` | The source's supported metrics, prerequisites, mapping graph, configuration, limitations, and focused examples |

These are internal organization boundaries, not supported third-party import
paths or a public API. File names within each subpackage remain implementation
choices. Use ordinary Python modules and native SSoT classes; no custom extension
manifest, discovery framework, or new registration protocol is required.

```mermaid
flowchart TD
    app["App configuration and registration"] --> integration["Enabled integration subpackage"]
    app --> shared["Private shared services"]
    integration -->|"receives and uses"| shared
    integration -->|"defines jobs and record mappings with"| ssot["Native SSoT / DiffSync"]
    integration -->|"declares model dependencies"| models["Nautobot core or installed model-owning apps"]
    shared -->|"queries only"| prometheus["Configured Prometheus HTTP API"]
```

An integration must not import a sibling integration's internals, reach into its
configuration, or call its job to satisfy a prerequisite. Common services must
not import integrations or branch on their names to interpret exporter facts.
The app's registration layer may name bundled integrations, but must not contain
their queries, mappings, or write rules. Register only enabled integrations; do
not eagerly import a disabled source's optional dependencies. This does not add
per-integration installation commands or independently versioned packages.

Supply the configured query client and run context at the integration boundary.
Each integration declares the data it needs and its interpretation; the shared
client handles Prometheus access without knowing the destination graph. Keep
source-specific freshness requirements, joins, identity rules, and ownership
decisions with the integration. Share mechanisms only where their behavior is
actually common. Do not hide source policy in mutable global state.

Each integration owns both its source interpretation and Nautobot projection.
This does not transfer ownership of destination database models: a model-owning
app still owns their structure and migrations. Document an integration's shared
service and model dependencies so a later extraction can move its code, tests,
and documentation together without pulling in another exporter's implementation.
Extraction will still need a separately designed public API and packaging work;
this design does not promise that moving a directory alone is sufficient.

### Extensibility deliberately deferred

The first release has one package, one release stream, and bundled integrations
only. It does not provide an external adapter registry, entry-point discovery,
configuration containing Python import paths or remote repository references,
independent adapter installation, or a versioned public extension API. Do not
implement these mechanisms just to demonstrate the encapsulation boundary.

Custom or internal datasets and queries belong in a source integration's code
and tests in this repository. Arbitrary user-supplied PromQL or record mappings
are not new configuration options. A future integration can propose a bounded
query setting through its own interface review. After the nine follow-ups, the
project can separately evaluate independent repositories or externally supplied
adapters, using the internal boundaries as the starting point.

### Give each query result a clear name

Each exporter adapter declares named datasets, such as interface facts, MTUs,
and addresses. A dataset name identifies its purpose even when a PromQL
expression changes or removes the metric name. Its internal definition specifies
the query, required labels, units, and expected number of records per object.
Keep these definitions in the adapter; operators do not write a mapping language.
Reuse fetched results within the same run and evaluation time, not across runs.

| Source | Use |
| --- | --- |
| `up` and sample timestamps | Determine whether observations are eligible for import |
| `node_network_info` | Interface name, MAC address, administrative and operational observations |
| `node_network_mtu_bytes` | Interface MTU |
| `node_network_speed_bytes` | Not imported in the first release; it does not establish a physical interface type |
| `node_network_address_info` | Interface IP address and prefix length |

In node_exporter 1.12.1, address information requires the opt-in
`--collector.netdev.address-info` flag. Netclass and netdev are separate
collectors with independent filtering and failure conditions; HTTP success or
`up=1` alone does not establish complete interface/address coverage. Evaluate
relevant `node_scrape_collector_success` evidence. Disabled address collection
and an empty address inventory must not be treated as the same result.
The address collector enumerates the exporter's network namespace. Deployment
must verify that it observes the host namespace, not only a container's interfaces.

Evaluate node_exporter's optional `ethtool` collector as additional interface
evidence: driver, firmware, bus information, supported port media, and supported
or advertised link modes. These are source observations, not permission to infer
an exact physical connector or installed transceiver from speed alone. Enabling
the collector and any new field mapping require their owning configuration and
review; it is not assumed enabled on the fleet.

The implementation must distinguish the MAC-valued `address` label on
`node_network_info` from the IP-valued `address` label on
`node_network_address_info`. Its `netmask` label is a prefix length.

### Match facts to the right device

Combine interface facts using the explicitly bound target and interface name,
never the interface name alone. Two Devices can both have an interface named
`eth0`. Preserve multiple addresses on one interface rather than selecting only
one address. Check each dataset's expected number of matches before combining it
with another dataset. Hold conflicting duplicates or ambiguous matches; never
choose the first or last record silently. Replica merging is unsupported in the
first release; duplicate observations must not create duplicate inventory.

Create source-owned persistent interfaces only on bound Devices. Include
physical NICs, radios, VLAN interfaces, bonds, bridges, loopbacks, and tunnels
when observed and selected by the binding's interface policy. Deployment-owned
rules exclude transient pod/container endpoints. Hold unmatched interfaces rather
than treating every observed interface as persistent or silently omitting
unresolved records. Selection does not establish its native Interface type.

An interface name is scoped to its bound Device; it is not a cross-device
identity. Preserve existing records and other sources' ownership. A collision
with an unowned or differently owned interface or address is held for review,
not automatically adopted. In particular, preserve Tailscale-owned interfaces
and address assignments.

Create observed IP addresses and assignments in the resolved Namespace only when
their containing Prefixes already exist and their ownership is unambiguous.
An address must resolve to one existing eligible IPAM parent without causing
implicit Prefix creation.

#### Per-device address namespaces

The optional binding field `address_scopes` is a list of rules with exactly
`interface_include`, `prefixes`, and `namespace_id`. Each rule requires a
nonempty list of case-sensitive interface globs, a nonempty list of canonical
IPv4/IPv6 network CIDRs, and an existing Namespace UUID. Match both the interface
and address prefix. All matching rules must select one distinct Namespace;
overlap within one Namespace is valid, and rule order has no priority.

A complete synthetic binding is:

```json
{
  "integration_id": "11111111-1111-4111-8111-111111111111",
  "namespace_id": "22222222-2222-4222-8222-222222222222",
  "target_labels": {"job": "node", "instance": "192.0.2.10:9100"},
  "interface_include": ["eth*", "br-*"],
  "interface_exclude": ["veth*"],
  "address_scopes": [
    {
      "interface_include": ["eth*"],
      "prefixes": ["192.0.2.0/24", "2001:db8:1::/48"],
      "namespace_id": "22222222-2222-4222-8222-222222222222"
    },
    {
      "interface_include": ["br-*"],
      "prefixes": ["172.17.0.0/16", "2001:db8:2::/48"],
      "namespace_id": "33333333-3333-4333-8333-333333333333"
    }
  ]
}
```

Omitting the field preserves top-level Namespace selection and the existing
scope revision. A present field never falls back to `namespace_id`; an empty
list selects no addresses. Null, malformed rules, unknown keys, and noncanonical
CIDRs fail binding validation. No match yields `unmatched-address-scope`;
distinct matching Namespaces yield `ambiguous-address-scope`. These holds appear
in the native held report without authorizing IP or assignment writes.
Top-level interface selection and loopback/link-local exclusions remain in force.

Native IP identity is Namespace plus host. Assignment identity additionally
includes Device and interface. Identical hosts on distinct Devices may exist in
distinct Namespaces. Matching observations in one Namespace share one IP with
per-Device assignments; incompatible masks or parents remain holds. Resolve
containing Prefixes and native lookups in the selected
Namespace. Do not create Namespace or Prefix prerequisites or adopt other owners.

Mapping edits reset absence confirmation. Rule order, duplicate equivalent
rules, and order within their lists do not change the canonical revision.
Preserve existing records and assignments outside an edited mapping with
`namespace-outside-scope` coverage. Missing or conflicting mappings give unknown
coverage with the corresponding held reason and cannot authorize removal or
deprecation, even with healthy historical absence evidence. After an owned unlink,
native IP endpoint ObjectChange membership and assignment-provenance history can
establish the former interface. Require its current Device ownership and name,
the current mapping, and native Device coverage history proving the unchanged
scope revision and eligibility checkpoint at unlink. Revalidate that evidence at
write time. This permits the normal unassigned-IP `Deprecated` lifecycle without
new persistent fields. Missing or ambiguous interface/unlink/checkpoint history
instead produces `missing-address-scope-interface` unknown coverage and retains
the IP. The connector does not infer routing from the address alone.

The connector never moves IPs between Namespaces. The deployment owner handles
deliberate namespace migration while preserving native identities and assignments.
A source observation resolving to another Namespace can create a new native
identity while the old record remains retained; this is not a migration mechanism.
Retained detached records can require explicit operator retirement.

Exclude IPv4 host-local addresses in `127.0.0.0/8` and the IPv6 host-local address
`::1` from first-release IPAddress and assignment imports. This is connector
filtering policy, not a Nautobot restriction. Keep observed, eligible loopback
Interfaces; import eligible addresses outside these ranges even when assigned
to a loopback interface. Select exclusions by address, not by an interface-name
pattern. Do not add per-host Namespaces or special binding fields solely to
represent localhost. Treat these addresses as intentionally outside the supported
address scope, not as failed collection. Any previously owned records excluded
by this policy follow the preserve-and-report scope-exclusion rules.

Service bindings to host-local addresses are a reason to revisit this boundary.
A future service-inventory design must represent which host or execution context
owns the endpoint, its transport and port, and relevant service dependencies.
Repeated localhost IPAddress records alone do not establish that topology.
Service collection and its address-scope mapping are outside this release.

Exclude IPv4 link-local addresses in `169.254.0.0/16` and IPv6 link-local addresses
in `fe80::/10` from first-release IPAddress and assignment imports. Retain eligible
Interfaces and their other eligible addresses. This is an explicit connector
scope policy, not evidence that link-local addresses are unused or unimportant.
Report the address coverage as intentionally excluded; preserve and report any
previously owned excluded records without starting disappearance confirmation.
Do not create Namespaces or new scope mappings for these addresses in this release.

Revisit link-local address import when modeling network links or services that
depend on these addresses. The same address can identify distinct endpoints on
different links or nodes; a future mapping must establish that scope explicitly.
NodeLocal DNS is one concrete service-inventory use case, as documented in the
[homelab link-local usage check](../../research/2026-09-22-link-local-usage.md).
A deployment-owned follow-up tracks the inclusion investigation; it does not
change the first-release exclusion.
Other overlapping address scopes still require explicit disambiguation: matching
address text alone never authorizes merging distinct entities.
Do not create Devices, Namespaces, or Prefixes. Do not infer a physical media
type from link speed, or infer VLAN/bridge/bond relationships from names alone.
Do not invent native fields or use ObjectMetadata as a storage area for unmapped
inventory. Leave unsupported facts in Prometheus and report the coverage gap
until an appropriate destination field or model is approved.

### Ownership and permitted writes

| Record or fact | Permitted behavior |
| --- | --- |
| Bound Device, Namespace, containing Prefix | Read and validate native fields; never create, rename, or repurpose. Source metadata on a Device is separate from changing its native fields |
| New eligible Interface or IP address | Create only within the bound scope and record this integration's ownership |
| Existing Interface, IP address, or assignment owned by this integration | Reconcile source-owned observed fields without manual overrides; remove assignments only when established obsolete; preserve endpoint records, unmanaged fields, and administrator lifecycle choices |
| Existing unowned or differently owned record | Hold a collision; matching values do not authorize adoption or transfer |
| Link state, current speed, and other unmapped facts | Link state stays in Prometheus and is not imported into Nautobot. Other unmapped facts remain in Prometheus until an appropriate inventory field/model is approved; do not store a second inventory inside ObjectMetadata |

The other inventory sources in the intended deployment include UniFi and
Tailscale connectors. They are examples of independent owners, not dependencies
of this package. First-owner-wins is the initial policy: the first importer to
create an eligible record owns it; later importers recognize that ownership and
leave it unchanged. Simultaneous attempts must not create duplicates or claim
the same record for two owners. Recheck ownership when applying writes.
Capturing competing datasets, resolving their conflicts, and fusing records
across sources are future improvements, not first-release requirements. The
ownership metadata schema is specified below. Native inventory
writes follow the field contract below.
Recognize deployment sources' existing ownership evidence rather than requiring
them to adopt this app's metadata schema. For example, the configured UniFi
connector uses an ownership tag. Unknown evidence is a held conflict, not
permission to take over. This app cannot impose its lifecycle policy on another
connector; changing those connectors is separate work in their owning repositories.

### Native field contract

Use existing Nautobot fields, not new custom inventory fields. The connector
defines which source facts may populate them and when writes are eligible.
Ownership, freshness, scope, and prerequisite checks apply to every write.

| Record | Creation | Subsequent importer writes |
| --- | --- | --- |
| Interface | Bound `device`, observed `name`, native `type`, `Active` status, and valid `mac_address` and `mtu` when available | Source-owned `mac_address`, `mtu`, and approved lifecycle transitions |
| IPAddress | Observed `host` and `mask_length`, existing containing `parent` Prefix in the bound Namespace, `Active` status, and native `Host` type default | Source-owned `mask_length` and approved lifecycle transitions |
| IPAddressToInterface | A verified link between eligible existing endpoints | Create verified links and delete confirmed-obsolete owned links, preserving endpoint records |

For a new eligible Interface, use a native type when evidence establishes it;
otherwise use the native `Other` value (`other`). This is a connector-selected
fallback, not a new type or an inference that the interface is physical. Exact
source-to-type evidence mappings follow the dataset contract below. Never
infer a physical connector from observed speed or classify from a name alone.
An unresolved selection still holds creation; `Other` does not bypass exclusion of
transient pod/container interfaces. Do not subsequently overwrite an
administrator-selected Interface type.

For example, an eligible `eth0` with a valid MAC and MTU but insufficient type
evidence can be created as `Other`. An administrator can later select its precise
native type without the importer resetting it on the next run.

Preserve descriptions, roles, tags, manually selected types, VLANs, cabling,
and Device primary-IP choices. Do not infer DHCP or SLAAC assignment from an
observed IP address; `Host` is the native creation default, not proof of static
address configuration. Leave other fields at native defaults on creation and
out of subsequent importer updates. In particular, native `enabled=True` on a
new Interface is a model default, not observed link state; the importer does
not synchronize `enabled` from source administrative or operational state.

Missing optional MAC or MTU observations must not erase existing values. Invalid
observations are held and reported rather than written as placeholders.

Source-owned observed facts are authoritative: change MAC, MTU, or address prefix
length at the source, not through an override in Nautobot. A direct Nautobot edit
to an importer-owned observed field is drift; the next eligible apply reconciles
it to the fresh, valid source value. There is no field pinning, manual-edit
adoption, or record-level exemption to preserve a contradictory value. This is
connector reconciliation policy, not a claim that native Nautobot forms or APIs
prevent edits. It adds no read-only UI or API enforcement.

For example, when Prometheus reports MTU 1500, changing the owned Interface's MTU
to 9000 in Nautobot does not override that observation: the next eligible apply
restores 1500. To record MTU 9000, change the NIC configuration through its owning
configuration workflow; import 9000 once valid source evidence reports it.

This authority is limited to the approved observed-field allowlist on owned
records. Preserve other importers' records and administrator-managed fields
outside that allowlist. Lifecycle status follows the separate rules below; it is
not an observed NIC configuration value. Only evidence of administrator lifecycle
changes uses the native history checks specified below.

Interface names and Device links identify records and are not
renamed or moved by an update. IP host changes are not in-place address edits,
and imports do not reparent existing addresses or rearrange Prefixes.

Native references: [Interface fields and defaults](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/dcim/models/device_components.py),
[Interface type choices](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/dcim/choices.py),
and [IPAddress fields and defaults](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/ipam/models.py).

### Inventory facts versus ObjectMetadata

Use native inventory fields where they fit. For a missing property, relationship,
or record type, use an explicitly approved custom field, custom relationship, or
app-defined model. ObjectMetadata records who supplies or owns a fact and the
binding used to locate its source. Collection times, freshness, and coverage
are connector interpretations reported through native history, logs, artifacts,
and supported metadata, not a separate observation subsystem or inventory
fields. Coverage counts describe collection, not component records.
Do not put disk capacity, firmware, link speed, component lists, or topology
inside an ObjectMetadata JSON payload as a substitute for inventory modeling.
This follows [Nautobot's ObjectMetadata purpose](https://docs.nautobot.com/projects/core/en/stable/user-guide/platform-functionality/objectmetadata/).

Retain the `node_exporter binding` metadata type. Any additional metadata schema
must use native capabilities and respect this distinction. Preserve
administrator-managed fields outside the observed-field allowlist. Observed link
state does not authorize changing a Device's
lifecycle status or administrative intent. Review reports may explain unsupported
coverage; they must not become a persistent parallel inventory of raw metrics.
This integration does not copy observed link up/down into `status`, `enabled`,
custom fields, or ObjectMetadata. Live operational-state display is separate
from inventory synchronization and outside this deliverable.

### Inventory changes and collection observations

Inventory records retain when they were last changed and their change history.
A successful check that finds no inventory change must not update the entity's
last-changed timestamp. Neither a failed collection nor aging observations may
set an entity-level staleness field, change its lifecycle status, or disable it.
Native SSoT records the sync attempt. The connector reports the collection
evidence and coverage through those native mechanisms; the framework does not
automatically maintain a last-successful-observation record for every entity.
History entries and ObjectMetadata may refer to an entity without being core
inventory fields. Do not add an inventory `last_seen` or `stale`
field as a substitute for SSoT bookkeeping.

### Reversible inventory lifecycle

| Evidence | Behavior |
| --- | --- |
| New eligible object | Create it once and record ownership |
| Eligible evidence meets the applicable absence policy for an owned entity or assignment | After at least three distinct successful scrapes spanning at least 60 minutes, archive/inactivate an owned Interface or IPAddress under its lifecycle rules, or delete an obsolete owned assignment with native SSoT history. Entity records are preserved. Each action requires its own scope and eligibility checks |
| The same entity or assignment returns | Reactivate the existing entity, preserving its identity and history; recreate a removed assignment between eligible existing endpoints |
| Collection reports failure, has detected incompleteness, or supplies stale evidence | Record the problem in native job/sync history; leave affected inventory fields and lifecycle unchanged, regardless of outage duration. Undetectable address-read omissions carry the accepted residual risk described below |
| Another importer owns the record | Leave it unchanged and report the ownership conflict |

Include archived/inactive records in identity matching. Archival does not release
ownership or authorize another importer to adopt the record. Reactivation must
respect administrator lifecycle changes; do not treat every inactive record as one this
importer archived. A renamed or replacement entity still needs valid identity
evidence; archival does not permit heuristic matching.

Create new eligible source-owned Interfaces with the native `Active` Status.
After eligible disappearance confirmation, change an importer-managed `Active`
Interface to `Decommissioning`, retaining the record. If it returns, restore
`Active` only when this importer set `Decommissioning` and no administrator
override intervened. Preserve administrator-selected lifecycle states; presence
alone does not authorize changing them. The exact ownership and lifecycle-change evidence
follows the resolved bookkeeping contract below.

Create new eligible source-owned IPAddresses with the native `Active` Status.
After eligible disappearance confirmation spanning at least 60 minutes and three
distinct successful scrapes, change an importer-managed `Active` IPAddress to
`Deprecated` only if it is not still used by another assignment. If it returns,
restore `Active` only when this importer set `Deprecated` and no administrator
override intervened. Preserve administrator-selected statuses, including
`Reserved` and `Deprecated`. Retain the IPAddress record throughout the cycle.
`Deprecated` represents inventory lifecycle here, not IPv6 address lifetime.

These lifecycles reuse Nautobot's default Status options rather than requiring
custom statuses. Deployment CI ensures that the applicable Statuses are available
for each model before import; the importer does not create Status definitions.
The connector supplies the transition policy; a Status label alone does not
implement disappearance detection or reactivation. Interface lifecycle changes
do not change its enabled flag or represent link-down.

Assignment removal uses native deletion,
not a new archival representation, and requires its own ownership and absence
evidence.
No cascade to prerequisite Devices or other owners' records is authorized.
Missing required metrics alone are not evidence of object absence. Changes to filters
or collection scope must be distinguished from disappearance within that scope;
known intentional exclusions preserve affected inventory and assignments. Report
previously managed records outside the collection scope through persistent
source-specific ObjectMetadata and the job's review results; do not start or
advance disappearance confirmation for those records.
Retirement requires a separate explicit action. If collection resumes, evaluate
fresh evidence under the applicable scope, identity, and ownership rules without
counting the excluded period toward disappearance confirmation.

Only report an intentional exclusion when scope evidence establishes it. Missing
metrics alone cannot identify a filter change. If the cause is unknown, report
insufficient collection evidence and preserve affected inventory. The concrete
collection contract below supplies the scope prerequisite; standard metric results
must not be assumed to expose exporter filter settings.

### Unfiltered inventory collection

The first release requires an unfiltered feed of the inventory metrics and
labels consumed by the node_exporter integration. Apply inventory exclusions in
the connector, where their effect on previously owned records is known. This
does not require retaining every unrelated monitoring metric or importing every
interface and address. The approved interface-selection and address exclusions still
apply to Nautobot writes.

Deployment CI in the owning repositories must validate these prerequisites:

1. The exporter observes the host network namespace and host interface data.
2. Netclass and netdev are enabled, with address-info enabled and no interface
   include/exclude rules that remove devices from the required inventory datasets.
3. Scrape configuration collects the required collectors. Metric relabeling and
   any intermediate collection stages preserve their inventory and health
   samples and the labels needed for identity and joins.
4. Post-deployment checks verify the running exporter configuration, loaded
   scrape configuration, and expected metric availability through Prometheus.
   A rendered manifest or a successful scrape alone does not prove these checks.

Reject incompatible upstream filtering in deployment validation. Filtering
unrelated telemetry is allowed. The connector does not retrieve exporter flags
directly, read Prometheus administrative configuration, or introduce a separate
configuration-discovery service, scope-description synchronization protocol, or
custom collector. Deployment owns verification; the reusable app documents this
required collection contract rather than managing host or cluster configuration.

At runtime, require the existing fresh scrape, relevant collector-success,
query-completeness, identity, and ownership checks. CI verification does not
replace them. Missing evidence does not become an empty authoritative scan.
This contract trusts CI-managed configuration: an out-of-band filter change can
evade runtime detection and cause a missing record to be misinterpreted. Neither
the standard metrics nor this deployment contract prove absence with certainty;
the accepted silent address-read limitation also remains.

For example, collect `eth0`, `br0`, and temporary container interfaces into
Prometheus. The connector imports eligible interfaces and excludes temporary
ones under its binding's selection rules. Removing `br0` from the OS can start absence
confirmation after successful collection; adding an upstream rule that hides
`br0` must fail deployment validation. Changing a connector exclusion is a known
scope change: preserve affected records, report their coverage condition, and
reset absence confirmation rather than treating the exclusion as disappearance.

### Create records before linking them

The exporter adapter owns the write order in code. Operators do not configure
the order or manually arrange jobs to create a source's related records. Each
new exporter integration must declare and test the prerequisites of its writes.
This is part of that integration, not a separate general-purpose ordering engine.

For the initial node_exporter integration:

1. Validate the existing Device, Namespace, containing Prefixes, and ownership.
2. Create or update eligible Interfaces and IP addresses. These two groups do
   not require an order relative to each other.
3. Reconcile assignments: create links only after both endpoints are available
   and eligible; delete only owned links independently established as obsolete.
   A failed replacement write does not itself establish that the old link is obsolete.

If an Interface or IP address is held for review, hold its dependent assignments
too. Include the prerequisite and its hold reason in the review report. Identify
held records before writing; unrelated eligible records can still be imported.
On unexpected write failures, retain completed writes and report failed or
unattempted changes for a later reconciliation. Do not silently drop a
relationship or invent a missing prerequisite to complete an import.

## Failures and review

A failed scrape, missing required metric, stale observation, or unavailable
source cannot archive, disable, delete, or otherwise change the affected
inventory. Retain last-good inventory and record the collection problem through
native SSoT reporting. Unaffected targets and independent eligible fields may
still be imported under the required/optional dataset rules.
A collection or validation failure must not become an empty authoritative scan.
Never use the Prometheus query evaluation timestamp as proof that an old sample
was freshly scraped.

### Missing information is not zero

Inspect Prometheus warnings and result completeness even when the API reports
success. A nonempty response `warnings` array holds every inventory change that
depends on that query result, including absence-based lifecycle changes. Do not
classify warnings as harmless or maintain a warning allowlist in this release.
Report the hold through native SSoT reporting without dumping raw responses.
Independent, warning-free queries can still support eligible changes; a warning
does not discard unrelated eligible changes. It does make the job fail when it
prevents required in-scope collection, under the outcome policy below. If a query covers several
targets, hold its dependent changes for all of them rather than guessing which
target the warning affects. Query failures are not empty datasets. Missing
optional facts leave existing fields unchanged, rather than setting them to
zero, blank, or null.

Report per-target dataset coverage and record counts using native job history
and the approved review artifact. Compare eligible source objects with the
owned destination records through DiffSync, distinguishing absent objects from
missing required datasets. Counts alone do not authorize lifecycle changes.
Established absence follows the entity-archival or assignment-removal rules. Do not require a
separate last-good baseline store. SSoT's native summary contains diff counts,
not a ready-made per-target collection baseline. Any need for cross-run coverage
comparison must first evaluate native history/artifacts, retention, and changes
to query scope. The bounded scope checkpoint below supplies only the boundary
that Prometheus cannot derive from Nautobot configuration changes. Do not use
a generic percentage-drop cutoff.

### Evidence for disappearance

Compare previously owned records with a fresh enumeration of the same bound
source scope. A successful query is insufficient: check fresh `up` and relevant
`node_scrape_collector_success` samples, enabled capabilities, and known collector
and metric-filter scope. Evaluate how reliably the source reports collection
errors; do not equate reported success with a guarantee of completeness.
These checks use Prometheus APIs only, not direct exporter access.

For node_exporter 1.12.1's sysfs netclass path, device enumeration and per-device
read errors propagate to collector failure. With verified filters and fresh
collector success, this can support detecting an interface missing from that
enumeration. A changed filter is a scope change, not proof of removal.

For an Interface, confirmed absence means the operating system no longer
enumerates it under its bound identity. It does not mean administratively down,
no carrier, defective hardware, or permanently retired hardware.

| Event | Source evidence and inventory behavior |
| --- | --- |
| An administrator deletes a persistent Linux bridge or VLAN interface | Successful enumeration no longer lists that interface; apply the 60-minute/three-scrape confirmation before changing its retained inventory lifecycle state |
| A USB network adapter is unplugged while the host remains reachable through another connection | If Linux stops listing its interface and collection remains eligible, apply the same disappearance confirmation |
| An interface is administratively disabled or its Ethernet cable is unplugged | If it remains enumerated, it is present. Another NIC or route can keep collection reachable, allowing administrative/link-down state to be reported for this interface. Neither state authorizes archival. If reachability is lost instead, treat that as collection failure |
| A host reboots, node_exporter stops, or Prometheus cannot reach it | Preserve affected inventory; failed collection cannot confirm disappearance, and confirmation restarts after recovery |
| Interface enumeration encounters a permission/read error, or the query fails or returns warnings | Hold dependent inventory changes; successful HTTP communication alone does not make the result eligible |

Driver removal or an interface rename can also remove the old source identity.
The importer does not infer physical retirement or automatically associate a
new interface name with an old record. Identity matching and ownership still
apply. Confirmed disappearance in the deleted-virtual-interface and
removed-adapter scenarios sets an eligible importer-managed Interface's Status
to `Decommissioning`, subject to administrator overrides.
Successfully reported link-down does not set `Decommissioning`; operational state remains
separate from inventory presence and does not expand the native-field allowlist.

Address collection has a narrower guarantee: `getAddrsInfo()` ignores errors
from an individual interface's `Addrs()` call and skips unparseable addresses.
The netdev collector can therefore report success despite an omitted address.
Fresh `up=1` and collector success do not prove complete address enumeration.
Repeated missing samples can reduce transient ambiguity but cannot prove that
such an error did not recur.

Use practical confidence checks for automatic removal of owned IP-to-interface
assignments: require fresh, successful collection, verified enabled capabilities
and unchanged filters/scope, and repeated absence. This policy accepts the
residual risk that repeated silent address-read errors can cause an incorrect
assignment removal. It is not proof of complete enumeration. Reported failures,
detected incompleteness, stale evidence, and unknown or changed scope do not
qualify as disappearance. Preserve endpoint records and record link removals
in native SSoT history; recreate an eligible returning link through normal sync.

An owned assignment must remain absent in at least three distinct successful
scrapes spanning at least 60 minutes before automatic removal. The same count,
window, and reset rules apply before an owned Interface or IPAddress becomes
inactive. Both the count and elapsed time are required; repeatedly querying one
scrape does not advance confirmation. A collection failure or scope change
restarts confirmation, and reappearance cancels the pending lifecycle change.
Stale or incomplete evidence cannot qualify toward confirmation. Evaluate native
history or Prometheus evidence before proposing additional persistent state.

Administrators can remove an obsolete assignment directly in Nautobot before
the automatic confirmation window expires. The window gates importer actions,
not administrator edits. Manual deletion is not a permanent suppression rule:
an eligible assignment observed again can be recreated by normal synchronization.
Ownership and administrator lifecycle-change evidence remain separate contracts;
neither permits overriding source-owned observed facts.

An exporter error-reporting fix is not a prerequisite to this confidence-based
policy. Do not add a second collector or bypass Prometheus. IPAddress entity
archival remains subject to its separate lifecycle and scope rules even though
it uses the same confirmation window. Removal of one link does not establish
that the address itself is absent everywhere it is used. Do not inactivate an
address that remains in use elsewhere or an entity whose collection failed.

Evidence: [interface enumeration](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/netclass_linux.go),
[address enumeration](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/netdev_common.go),
and [collector-success reporting](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/collector.go).

An offline target remains held without blocking unrelated healthy targets.
Missing required information holds the records that depend on it; missing
optional information does not invalidate otherwise eligible records. Keep the
coverage evidence in native job history and the existing review report, with
persistent coverage conditions in ObjectMetadata as described below. This does
not require a persistent query cache or another service.

### Persistent import coverage

Operators must be able to identify records no longer maintained by a source
without reading each job log. Store source-specific import coverage in native
ObjectMetadata, visible on the record's **Metadata** tab and in
**Extensibility → Object Metadata**. Job logs and the review artifact provide
supporting history, not the only way to discover an unresolved coverage condition.
No custom dashboard or inventory status is required.

Expose these human-readable fields through the connector-defined coverage JSON
MetadataType specified below, not custom inventory fields:

| Field | Purpose | Example |
| --- | --- | --- |
| Import source | Identify the exporter integration and configured source instance | node_exporter integration for the lab Prometheus connection |
| Import coverage | Describe whether this source still covers the record | Outside configured scope |
| Reason | State the supported cause without inferring operator intent | No current Device binding |
| Supporting evidence | Link to the job run that established the condition | Detecting job result |

Coverage describes management of Nautobot data, not whether a network interface
is present, up, or retired. Keep it separate from the entity's lifecycle Status
and ownership. An exclusion does not relinquish ownership or authorize adoption
by another integration. Missing evidence must be reported as unknown coverage,
not as an intentional exclusion. Do not attach metadata to IPAddressToInterface,
which does not support it; its per-assignment bookkeeping remains subject to the
separate ownership contract.

During a run, reconcile this integration's previously owned records against its
current configured bindings, including owned records no longer reached through
any current binding. Processing only the currently bound Devices is insufficient.
Apply updates persistent coverage metadata; dry-run reports proposed updates
without changing metadata. When coverage is re-established with eligible evidence,
clear the outstanding condition in the metadata while retaining native history.
Restoring a binding alone does not prove successful collection. Metadata updates
must not change the entity's native inventory fields or last-changed timestamp.

#### Inspect a record after removing its binding

Assume `server-a / eth0` and its address were imported by this integration.

1. Remove `server-a`'s binding through the deployment repository and CI, leaving
   the integration's scheduled job enabled.
2. On the next apply, the importer finds previously owned records without a
   current binding. It preserves the Interface, IPAddress, and assignment.
3. Open the Interface's **Metadata** tab, or browse **Extensibility → Object
   Metadata**. Read the import source, `Outside configured scope` condition,
   `No current Device binding` reason, and supporting job link.
4. To resume synchronization, restore the binding through deployment CI. The
   importer clears the condition after verifying coverage on a later apply.
   Retirement is a separate operator action; exclusion starts no disappearance
   timer.

These are required connector behaviors built on
[native ObjectMetadata storage and views](https://docs.nautobot.com/projects/core/en/stable/user-guide/platform-functionality/objectmetadata/),
not automatic SSoT functionality. A disabled or unscheduled importer cannot
refresh its metadata; this mechanism is not an independent job-health monitor.

### Review results

Show proposed and applied inventory changes through native SSoT diff and history.
Write held records to a job review artifact named `prometheus-held.json`. It must
identify the affected target or object, the reason for the hold, any prerequisite
that caused it, and what needs review. Report coverage separately from write
success: an apply of eligible records does not mean the whole fleet is complete.
The artifact's JSON fields are specified in the resolved reporting contract below.

#### Job outcome and non-transactional recovery

Mark the native JobResult failed when required in-scope collection or validation
fails, or an attempted inventory write fails. A run that successfully imports
some targets but cannot collect another required target is failed, not successful
with warnings. Failure describes whether the job fulfilled its required scope;
it does not mean that all inventory changes were rolled back.

Continue independent eligible work where safe. Retain completed writes and hold
changes whose prerequisites failed. Record the affected targets, failure reasons,
and applied versus failed or unattempted changes through native reporting. A later
run makes a fresh comparison and reconciles remaining eligible changes; do not
undo completed writes or replay an old diff as recovery.

Resume importing automatically on the next scheduled or manually started run
once fresh, valid evidence passes all applicable eligibility checks. Recovery
from stale metrics or collection failure requires no administrator acknowledgment,
unlock action, or separate retry mode. A prior failed job remains failed in
history; the new run records its own outcome. Recovery does not trigger a new
run outside the configured schedule.

Recheck identity, bindings, ownership, scope, and prerequisites before writing.
Fresh metrics do not resolve an ownership conflict or an ambiguous binding;
those changes remain held until their underlying cause is resolved. Clear an
outstanding coverage condition only after eligible evidence establishes restored
coverage, through the normal apply path. Dry-run only reports the proposed change.
Absence confirmation restarts after collection failure under the existing rules;
resuming imports does not bypass the confirmation window.

Intentional exclusions, missing optional observations, and waiting for the
approved disappearance-confirmation window are not failures by themselves.
They do not waive actual collection, validation, or write failures. Unresolved
required bindings, interface selections, ownership conflicts, or prerequisites
also fail the job, while independent eligible work continues.

For example, if nine required hosts synchronize and the tenth has stale required
metrics, retain the nine hosts' changes, preserve affected inventory for the tenth,
and mark the job failed. Once fresh metrics are available, the next run can
reconcile the tenth host without reverting or duplicating the other nine.

This is connector outcome policy using native job reporting, not automatic SSoT
coverage detection or a new transaction mechanism. Logging a warning or failure
message alone is not sufficient: implementation must verify that the native
JobResult actually reports failure without rolling back completed writes.

Use only safe, allowlisted identifiers and summaries in reports, not raw API
responses or credentials. Observation-only updates must not produce inventory
changes or advance entity last-changed timestamps. Report actual archival and
reactivation and assignment removal as inventory changes. Distinguish successful
writes from failed or unattempted changes under the approved apply-failure policy.

## Worked example

This example describes expected behavior, not new configuration fields. All
names and addresses are fictional. Assume identity, freshness, classification,
and required-field checks pass under the approved implementation contracts.

1. Nautobot already contains Device `server-a`, Namespace `lab`, and Prefix
   `192.0.2.0/24`. The Device has an explicit binding selecting the Prometheus
   target with `job=node-exporter` and `instance=192.0.2.10:9100`.
2. Prometheus supplies interface facts for `eth0`, MTU `1500`, and address
   `192.0.2.10` with prefix length `24`. None of the proposed records conflicts
   with an existing owner.
3. Dry-run proposes an Interface on `server-a`, an IP address in `lab`, and their
   assignment. It does not create any of them or change inventory metadata.
4. Apply creates eligible records with source ownership before linking the IP
   address to the Interface. A second identical run proposes no inventory change.

If `server-b` also has `eth0`, it remains a separate Interface under its own
binding. If `server-a`'s Interface already belongs to another owner, hold the
conflicting Interface and its proposed assignment. If its exporter stops
responding later, retain the existing records and report stale or unavailable
collection evidence in native SSoT logs. Inventory fields, lifecycle, and last-changed timestamps
remain unchanged. If a later complete collection establishes that an owned
Interface is absent, archive/inactivate it under the approved lifecycle rules.
If that same Interface returns, reactivate the existing record with the same
identity and history. Its lifecycle changes, unlike collection checks, are
inventory changes.

## Runtime and verification

The initial verification target is Python 3.12, Nautobot 3.2.4, and SSoT 4.6.1.
These are target versions, not a claim of tested support or the current live
deployment. Confirm deployed versions before building the application image.
Use `uv` for dependency management.

Use focused tests for exact binding selection, ambiguity, metric units, address
prefixes, ownership conflicts, stale or failed scrapes, dry-run behavior, and
the approved apply-failure behavior. Cover same-named interfaces on different Devices,
conflicting duplicates, multiple addresses per interface, missing optional
values, incomplete query responses, coverage loss, and prerequisite holds and
write order. Verify that observation-only checks and failures leave inventory
fields and last-changed timestamps unchanged. Test absence/archive/return cycles,
archived-record matching, administrator lifecycle changes, first-owner-wins, and
simultaneous create attempts without duplicates. Then run a live preview against
the existing Prometheus server and apply a bounded set of verified Devices through the deployment's
CI path. Confirm native Interfaces and IP assignments in Nautobot, unchanged
source systems, and unchanged records owned by UniFi and Tailscale.

Test removal of a binding while its imported records remain: apply must preserve
inventory and assignments and expose persistent source-specific coverage metadata
through the native views. Dry-run must report the proposed metadata change without
writing it. Test binding restoration with both failed and successful collection;
only eligible coverage clears the outstanding condition. Verify that reporting
an unknown cause does not label it an intentional exclusion and that coverage
metadata neither transfers ownership nor changes entity last-changed timestamps.

Include regression checks for metadata initialization during dry-run, missing
versus disabled collectors, independent collector filters, repeated scoped IPs,
and a failed write that DiffSync reports without propagating an exception.
Deployment checks must reject inventory-filtering exporter arguments, scrape
collector restrictions, and rules that drop required inventory samples or labels.
Test that unrelated telemetry filtering remains allowed. Verify host-network
visibility, enabled address collection, and deployed settings as well as rendered
configuration. Connector tests must distinguish an explicit importer exclusion
from unexplained missing data; neither can bypass the approved absence rules.
Test the native field allowlist on creation and updates: eligible unknown-type
Interfaces use `Other`, but unresolved interface selection remains held. Preserve manual
type corrections and all non-owned fields. Missing optional MAC/MTU observations
must not clear values. IPAddress creation uses native `Host` without inferring
DHCP/SLAAC; existing addresses are not moved between Prefixes or Namespaces.
Test selection within each bound Device: included observed names are eligible,
excluded names remain excluded even if included, and unmatched names are held.
Patterns must not create unobserved interfaces. Scope changes preserve previously
owned inventory and assignments and reset affected absence confirmation; unmatched
names must not be mislabeled as intentional exclusions. Test that selection does
not assign physical media types or bypass another importer's ownership.
Test direct edits to owned MAC, MTU, and mask-length fields: the next eligible
apply restores the source values, while invalid, stale, or missing evidence does
not trigger an overwrite. Changing the value at the source must propagate on an
eligible apply. No override metadata may suppress these reconciliations.
Test that observed `lo` remains eligible while `127.0.0.1`, another address within
`127.0.0.0/8`, and `::1` produce no new IPAddress or assignment records. An eligible
non-host-local address on a loopback interface must not be rejected by this
filter. Previously owned excluded records must be preserved and reported, not
treated as disappeared. No localhost-only Namespaces are created.
Apply the same exclusion and retention tests to `169.254.0.0/16` and `fe80::/10`,
including a configured NodeLocal DNS address. Confirm that non-link-local
addresses on the same Interface remain eligible and no link-local scope mappings
or Namespaces are created.
Test Targets API failure, absent/ambiguous target matches, missing or invalid
intervals, and different intervals across targets. Assert affected writes are
held without contacting exporter URLs or guessing a fallback interval.
Test successful query responses containing warnings: hold all dependent writes
and absence confirmation while allowing independent warning-free data to proceed.
Cover deleted persistent virtual interfaces and removed USB adapters separately
from cable disconnection, administrative disablement, host reboot, exporter
failure, and collector read errors. Do not interpret rename/driver-removal
scenarios as proof that physical hardware was retired.
Assert useful native failure history, accurate applied-change reporting, and
safe retries. Entity-archive previews must contain updates; obsolete assignment
previews must contain link deletions that preserve endpoints. Cover silent
address-read omissions separately from reported collector failures. Verify that
completed writes survive a later failure, dependent writes remain held, and a
fresh run reconciles remaining eligible changes without duplicates.
Test partial collection with nine eligible targets and one stale required target:
independent updates remain applied, affected inventory stays unchanged, and the
native job outcome is failed. Test write failures that DiffSync reports without
raising an exception; the overall job must still fail. Intentional exclusions,
absent optional values, and pending disappearance confirmation alone must not
cause failure. Verify failure evidence survives finalizing the job outcome.
Test a failed collection followed by fresh, valid evidence on the next run:
eligible imports resume without acknowledgment, the earlier job retains its failed
outcome, and no duplicate records are created. Fresh metrics must not bypass an
unresolved ownership or identity hold. Confirm that coverage metadata clears only
on an eligible apply and that absence confirmation restarts after failure.
No new public schema is implied by these tests.

## Resolved implementation contracts

These are connector policies using native models, not additional native SSoT
features. The [automated-decision record](../../research/2026-09-22-automated-decisions.md)
explains their tradeoffs for operator review. Implement the contracts below;
do not add discovery, override, or provisioning mechanisms to resolve a hold.

### Dataset requirements

All source writes require exactly one bound target, fresh `up=1`, successful
warning-free queries, and the relevant collector-success sample equal to 1.
Use `node_scrape_collector_success{collector="netclass"}` for interface facts
and additionally `collector="netdev"` for address facts. All required sample
ages must meet the target-derived limit. Validate labels, metric values, and
cardinality before projecting records.

| Write | Required source evidence | Missing or invalid evidence |
| --- | --- | --- |
| Interface creation or observed-field update | Eligible `node_network_info` row for the selected interface and healthy netclass | Hold affected interface and dependent writes |
| MAC | Valid nonempty MAC in that row's `address` label | Missing optional value preserves existing MAC; malformed value holds the MAC write |
| MTU | Positive integral `node_network_mtu_bytes`, within Nautobot's native range | Missing optional value preserves existing MTU; malformed value holds the MTU write |
| New Interface type | `node_network_protocol_type=772` may select native `virtual`; otherwise native `other` | Optional; never hold an otherwise eligible creation solely for unknown media |
| IPAddress or assignment | Valid `node_network_address_info` address and prefix length, eligible Interface, healthy netdev and netclass, existing containing Prefix | Hold affected address/link; excluded ranges remain intentional exclusions |
| Interface absence | Successful complete netclass enumeration under unchanged eligible scope throughout the confirmation window | Hold lifecycle change |
| Assignment/IP absence | Successful netclass/netdev collection with address-info enabled under the deployment contract throughout the window | Hold lifecycle/link change; the documented silent-read risk remains |

A healthy unfiltered Linux enumeration includes loopback; an entirely empty
interface dataset is insufficient evidence of complete enumeration. Empty address
results can represent no eligible addresses only after the collection prerequisites
are established. Do not infer collector enablement from emptiness. Match native
IP parents by Namespace and longest containing Prefix; fail ambiguity instead of
creating or moving Prefixes. Changes to an existing address's mask remain subject
to native validation and must not reparent it.

### Ownership and metadata schema

Deployment pre-provisions these MetadataTypes with `data_type=json`. The connector
uses `scoped_fields=[]`, validates each schema, and rejects duplicate metadata for
the same type, object, and source instance. Schema validation is connector code;
native ObjectMetadata does not automatically validate the JSON contract.

Native validation permits only one unscoped row of each MetadataType on an
object. The JSON `integration_id` identifies ownership; it does not create an
additional native uniqueness scope. If another integration already owns that
row, preserve it and hold the conflicting update. This release does not attach
parallel same-type coverage rows for several Prometheus instances to one object
or bypass native validation to do so.

| MetadataType | Attached to | Version 1 JSON fields |
| --- | --- | --- |
| `node_exporter binding` | Device | `integration_id`, `target_labels`, `namespace_id`, `interface_include`, `interface_exclude`, optional `address_scopes`, as defined above |
| `node_exporter ownership` | Interface, IPAddress | `schema_version: 1`, `integration_id`, `device_id`, `created_by_job_id`, `lifecycle_change_id` (UUID or null) |
| `node_exporter assignment ownership` | Interface | `schema_version: 1`, `integration_id`, `assignments` mapping assignment UUID to `{ip_address_id, created_by_job_id}` |
| `node_exporter coverage` | Device, Interface, IPAddress | `schema_version: 1`, `integration_id`, `coverage`, `reason`, `job_result_id`, `job_url`; Device entries additionally contain `scope_revision` and `eligible_since` (UTC timestamp or null) |

UUID fields reference native records and are validated explicitly; they are not
database foreign keys. `coverage` is `covered`, `outside-scope`, or `unknown`.
The source is identified by the metadata type and integration UUID; the native
integration name can supply display text. `reason` is a safe connector-defined
reason code, and `job_url` is the local native JobResult URL, not a source URL.
Update current-condition metadata only when its condition, scope, or eligibility
boundary changes. Do not rewrite it on every unchanged successful check.

Create ownership only alongside a newly created record. Pre-existing records
without valid ownership by this integration are held. Interface ownership also
requires its exact Device; IP ownership validates its immutable creator Device
and creating JobResult independently of observing Devices. Recognized
UniFi tags or Tailscale metadata remain foreign ownership. These recognition
checks are conservative read-only checks, not dependencies on those apps or
permission to rewrite their metadata. Multiple or conflicting markers are held.
Recheck ownership under database locks before every write.

Assignment provenance lists only native link UUIDs, endpoint UUID references,
and creating job IDs. It does not duplicate addresses, interface facts, or
topology. A link is owned only when its actual UUID and endpoints match the
provenance entry. A manually deleted/recreated link with a new UUID is not adopted.
Create/delete the link and its provenance entry in the same short transaction.
Use the same per-record atomicity for entity creation and its ownership; this
does not wrap the whole sync in a transaction. Resolve uniqueness races as holds,
never as permission to adopt the winning record.

An imported IPAddress belongs to one integration and preserves its first creator
Device and JobResult. Multiple eligible interfaces across verified Devices in
that integration may share one IPAddress and have separate native assignments.
The identity remains `(namespace_id, host)`; observations must agree on mask and
resolve to the same native parent. Disagreements remain explicit holds, including
disagreements from observations whose interfaces are foreign. A foreign interface
cannot grant write authority or acquire an owned assignment. A new IP chooses
its creator deterministically from eligible Device IDs. Separate Namespaces
represent distinct routing scopes and retain separate IP identities.

Recheck current bindings, exact interface ownership, IP creator authority and
parent identity under stable ordered Device locks before writing shared records.
An eligible positive observation can keep or restore the shared IP as Active
even if another participant has incomplete collection. Coverage aggregates all
proven participants: it is covered only when all relevant participation is
covered, unknown when participation is uncertain or mixed, and outside-scope
only when all proven participation is intentionally excluded. No public input
or ObjectMetadata schema is added.

### Lifecycle provenance and confirmation

On creation or an importer-controlled status change, record the native
ObjectChange UUID that establishes the new status in `lifecycle_change_id`.
Before a later lifecycle transition, verify that this change still exists and
that subsequent native change history contains no intervening status change.
Use native snapshots to compare status, not the username alone. A description
edit does not block lifecycle automation. An administrator status change does;
missing or insufficient history also holds the lifecycle write. Other eligible
source-owned facts still synchronize. No observed-fact override is introduced.
Only record a status-change marker after native history proves the change.
Implementation tests must verify history attribution under the real job context.

The Device coverage checkpoint solves a specific gap: Prometheus cannot know
when a Nautobot binding, exclusion policy, or dataset definition changed. Derive
`scope_revision` from canonical non-secret binding configuration, address policy,
and the adapter's dataset-definition revision. Set `eligible_since` on the first
eligible apply for that revision. Reset it on a scope change or detected required
collection failure; establish it anew on recovery. Do not reset it for unrelated
targets' failures, failed inventory writes, or unchanged successful collection.
This is bounded current-condition metadata, not a per-object observation ledger.
Dry-run may report a proposed checkpoint but cannot establish one for apply.

Evaluate absence using raw range-vector samples returned by `/api/v1/query`,
not interpolated `/query_range` evaluation points or repeated instant queries:

1. Limit evidence to the current scope and samples at or after `eligible_since`.
   Retrieve at least 60 minutes plus three scrape intervals of relevant history.
2. Require at least three distinct successful scrape timestamps spanning at
   least 60 minutes, ending with fresh eligible evidence. Any failed relevant
   collector/scrape resets the window. Gaps exceeding the freshness allowance,
   warnings, missing history, or inconsistent dataset timestamps hold the change.
3. Require the entity or assignment to be absent throughout that qualifying
   window. Reappearance cancels confirmation. Historical samples before a scope
   reset cannot advance confirmation.
4. Recheck ownership and lifecycle provenance. Delete only matching owned link
   UUIDs; preserve endpoints. Interfaces may enter Decommissioning under their
   status policy. An IPAddress may enter Deprecated only when no assignments
   remain, including manual or VMInterface assignments. If link deletions have
   not completed, defer IP deprecation to a later reconciliation. Each link's
   absence evidence comes from that link's Device and interface. Final shared-IP
   absence requires every participant, reconstructed from creator identity,
   native assignments, validated provenance and native ObjectChange history.
   Missing or ambiguous history, incomplete collection and removed or changed
   bindings retain inventory; none establishes disappearance. Returning source
   facts reuse the original IP identity.
5. Record actual inventory changes through native SSoT/change history. If
   Prometheus retention is insufficient, hold absence actions while continuing
   eligible present-object imports; do not add an observation database fallback.

### Connection contract

Use `ExternalIntegration.extra_config.auth_type` with an explicit value of
`none`, `bearer`, or `basic`. These are connector-defined values inside a native
configuration field. Reject absent/unknown modes and unsupported extra keys.

| Mode | Native SecretsGroup mapping | Transport |
| --- | --- | --- |
| `none` | No SecretsGroup | Explicit deployment-selected HTTP or verified HTTPS |
| `bearer` | Access type `HTTP(S)`, secret type `token` | Verified HTTPS; send Authorization Bearer |
| `basic` | Access type `HTTP(S)`, secret types `username` and `password` | Verified HTTPS; HTTP Basic authentication |

No mode silently falls back to unauthenticated access. Retrieve secrets through
native providers; never store values in configuration or reports. Native
`remote_url` must be an absolute literal HTTP(S) URL with no user information,
query, fragment, or template expressions. Preserve its optional path prefix.
Native `http_method` must be blank or GET; `headers` must be empty. The connector
sets its own JSON Accept header and authentication header. Reject unsupported
settings rather than silently discarding them.

Require native `timeout` to be positive. For HTTPS, require `verify_ssl=true`;
use `ca_file_path` when supplied, otherwise the system CA trust. A configured CA
file must exist and be readable by the worker. Do not disable verification,
follow redirects, consult `.netrc`, inherit proxy credentials, or log response
bodies. No OAuth-refresh client, client-certificate mode, or arbitrary templated
headers are part of this release. Homelab connectivity uses the approved internal
service endpoint; this contract adds no external exposure or source credential.

### Reporting contract

Use Nautobot 3.2.4's native `Job.fail()` to mark a completed but incomplete run
failed without aborting safe independent work. Preserve SSoT's own failed-write
evidence and verify both native JobResult and Sync reporting. Raising an exception
is reserved for errors that prevent further safe work; neither path rolls back
completed record operations. Logging a failure message alone is insufficient.

All unresolved required work is actionable failure: invalid/ambiguous bindings,
unmatched interface selections, ownership conflicts, missing prerequisites,
invalid required evidence, or unsuccessful writes. Invalid optional values are
reported as failed validation of that field; merely absent optional values are
not failures. Intentional exclusions and pending absence windows remain normal.

`prometheus-held.json` has this versioned shape:

```json
{
  "schema_version": 1,
  "integration_id": "11111111-1111-4111-8111-111111111111",
  "job_result_id": "33333333-3333-4333-8333-333333333333",
  "dryrun": true,
  "held": [
    {
      "device_id": "44444444-4444-4444-8444-444444444444",
      "model": "dcim.interface",
      "object_id": null,
      "interface": "br1",
      "address": null,
      "reason": "unmatched-interface-selection",
      "prerequisite": null,
      "remediation": "Review the binding's interface selection rules."
    }
  ]
}
```

Each held entry uses only these allowlisted fields; nullable IDs cover records
not yet created. `model` is a supported native model label or `binding`.
`prerequisite` is a safe reason code or null. Reason codes distinguish ambiguous
target, invalid binding, collection failure, stale evidence, query warning,
unmatched selection, ownership conflict, missing Prefix, invalid field, missing
history, and failed write. Never include raw labels, exception strings, URLs with
credentials, or source payloads. A full collection failure may prevent object
enumeration; emit a binding-level entry instead of inventing affected objects.

Native references: [connection model](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/extras/models/models.py),
[metadata models](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/extras/models/metadata.py),
[change history](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/extras/models/change_logging.py),
[Job.fail](https://github.com/nautobot/nautobot/blob/v3.2.4/nautobot/extras/jobs.py).

## Dependencies and completion criteria

The monitoring deployment must expose interface and address metrics for the
selected hosts. Missing address metrics prevent address import; they are not
permission for the connector to scrape exporters directly. Exporter coverage and
collector enablement are deployment work, not additional app features.

The app is ready for the first live import when its CI passes, the image includes
the pinned package, the node_exporter SSoT job is registered, and a preview
produces an explainable diff for explicitly bound Devices. The wider inventory
goal remains open until managed-host scrape coverage and persistent-interface
coverage are reconciled. Standard node_exporter metrics do not establish the
complete VLAN, bridge, and bond membership graph.

Completeness is measured by an explicit coverage report: present, unsupported by
the source, collector disabled, filtered, ambiguous, stale, or inaccessible.
Report unknown causes as unknown; the query API alone cannot always distinguish
a disabled collector from filtering or a genuinely empty result. An absent
metric alone does not establish that the hardware or relationship is absent.
Automatic entity archival and assignment removal require the approved
completeness and absence tests above.

### Deployment responsibilities

The Prometheus deployment repository owns scraping, exporter coverage, and
network access. Host repositories own exporters outside that deployment. The
Nautobot service repository owns the pinned app image, native connection
records, bindings, and schedules. Deployment-specific names must not be
hardcoded into the reusable package.

Use the in-cluster Prometheus service from the Nautobot job worker; do not add
an ingress or bypass human authentication to make queries possible. Validate
worker-to-service connectivity before claiming deployment readiness. Native
`ExternalIntegration` and `SecretsGroup` records are the connection boundary,
not a host-side command or SSH workaround.

Fleet scrape coverage is a deployment prerequisite, not a fact inferred from
the presence of the cluster's exporter DaemonSet. Respect the light-node
resource constraints and reconcile non-cluster hosts separately. The cluster's
scrape-time `node` label identifies a Kubernetes node, not automatically a
Device hostname or stable physical identity; bindings must use verified label
sets. Enable address collection through the owning deployment and verify actual
metrics before enabling address writes. Comprehensive fleet collection requires
the deployment-owned coverage prerequisite. A bounded first import may use
already verified targets, but cannot establish full coverage or waive that
prerequisite. Completing collection coverage does not resolve the address-error
signaling limitation described above.

Persistent deployment configuration is declared in its owning repository and
applied through CI. Do not establish desired state with ad-hoc API, UI, or
Kubernetes changes. Automation-only secrets belong in the deployment secret
store; deployment configures Nautobot's access to them. The reusable app does
not require direct access to that secret store or to source-system administrator
credentials.

Before the first apply, deployment owners must provide the preconditions listed
above and an enabled, pinned image. Use a bounded set of verified Devices for the
first preview and apply. Do not change unrelated Kubernetes resources. Missing
deployment automation is work for its owning repository, not permission to embed
infrastructure management in this connector. Private inventory notes can help
operators prepare bindings but are not an application dependency.

## Smallest path for adding an exporter

For an exporter supported by the installed app release:

1. Its owning repository deploys/configures the exporter through CI, if needed.
2. The cluster configuration makes Prometheus scrape it and retain the required
   identity labels and inventory metrics. Verify scrape and collector health.
3. The Nautobot deployment enables that exporter integration and supplies its
   explicit bindings, selecting the existing Prometheus ExternalIntegration.
4. Run the new source's native SSoT preview, review the diff, then enable apply
   and scheduling through the existing deployment process.

For an unsupported exporter, add its self-contained integration subpackage,
source-specific tests and documentation, and explicit app enablement/registration.
Declare any package or model dependencies and deploy a release containing it
before step 3. Existing source integrations should not need edits. Change shared
services only for a demonstrated common need, not to add source-specific branches.
New native model types or relationships still need a deliberate mapping;
arbitrary exporter support is not a configuration-only operation. This work is
the relevant follow-up task, not part of the initial node_exporter deliverable.

The independent follow-ups are smartctl disk inventory, SNMP network inventory,
Windows host inventory, Redfish components, Kubernetes objects through
kube-state-metrics, libvirt VMs, DCGM GPUs, IPMI inventory assessment, and broader
node_exporter host/storage facts. None must be implemented, installed, or tested
end-to-end to complete the first source. Their issue links and capability research
are in the optional [exporter survey](../../research/exporter-inventory-coverage.md).

Preserve three extension requirements now: a future target may represent many
devices rather than one host; one device may have many components; and different
exporters may observe the same asset. Each integration must define its own
identity scope, relationships, and field ownership. The shared query client must
not assume that every result becomes an Interface or that every target is a
Device. Future source schemas and public settings need their own approval.

## Extending the record graph

Specify the first-release graph precisely. Use the nine follow-ups to check
extension needs, not to require a complete future schema before the first import.
The examples below describe shapes the architecture must allow, not approved
Nautobot model selections or evidence that an exporter supplies every connection.

| Follow-up group | Shape the design must accommodate |
| --- | --- |
| smartctl, Redfish, DCGM, IPMI assessment, broader node_exporter facts | One host can have many components; two sources can describe the same component. Source identifiers and field ownership must remain separate |
| SNMP | One exporter can report many managed devices, each with its own interfaces. The exporter process is not the asset identity |
| Windows | Another metric schema can contribute to the same kinds of host/interface/address records without changing the Prometheus client |
| libvirt and kube-state-metrics | One source can describe multiple workloads and relationships among hosts, workloads, interfaces, and storage. Physical and virtual identities must remain distinct |

### Contract for a new integration

1. Declare the destination record types and connections, their identities, and
   whether each is an existing prerequisite or source-owned write target.
2. Define the fields it may write and the evidence for each connection. Honor
   first-owner-wins and hold conflicts with an existing owner; record fusion is
   not part of the initial policy. Separate SSoT observations from inventory and
   define reversible lifecycle handling for each supported model.
3. Define parent prerequisites and link creation order. Missing prerequisites
   hold dependent records; the integration cannot silently provision records
   owned by a different integration to make its job succeed.
4. Declare required Nautobot apps, versions, and schema definitions. A missing
   model must produce an actionable dependency failure, not fallback storage in
   metadata or a runtime-created model.
5. Test that integration's graph and mappings while keeping the Prometheus
   client independent of destination models. Keep its tests and fixtures isolated
   from sibling integrations; verify that disabled integrations are not registered
   or loaded for their optional dependencies. Reuse SSoT machinery; do not add a
   generic graph engine or public mapping language merely to anticipate growth.

### Adding properties, connections, or record types

| Need | Preferred extension |
| --- | --- |
| An existing Nautobot model already represents the concept | Use its native fields and relationships |
| An additional property on an existing object | An approved custom field |
| An additional connection between existing object types | An approved custom relationship |
| A new kind of inventory object with its own identity and lifecycle | A model supplied by an existing or purpose-built Nautobot app |

The app defining a new model owns its structure, validation, migrations, and
public API. The SSoT integration declares that dependency and owns the mapping
from Prometheus facts to its records. Shared inventory models should not depend
on which exporter happens to collect their facts. SSoT supports mappings to
app-provided models, custom fields, and custom relationships; see its
[modeling guide](https://docs.nautobot.com/projects/ssot/en/latest/user/modeling/).

Approve and deploy schema changes before enabling the corresponding import.
New database models require app code and migrations; custom fields and
relationships require version-controlled definitions. Execute persistent changes
through the owning repository's CI, not inside a data import. Do not infer or
create record types automatically from metric names. This extension policy
does not add custom inventory models to the initial release or change its scope.

## Packaging decision and tradeoffs

| Option | Tradeoff |
| --- | --- |
| One app, encapsulated internal integration subpackages — selected | One transport implementation and release stream; each source owns its job, mappings, tests, and docs. No sibling dependencies. App upgrades still require regression checks for enabled and disabled sources |
| One installable SSoT app per exporter | Independent releases and maintainers, but repeats packaging/CI or introduces a separately versioned shared client library; no extra runtime isolation when installed in the same Nautobot worker |
| One generic metric-to-model configuration engine | New exporters can sometimes be expressed as configuration, but the configuration must encode joins, identity, units, ownership and error policy; it becomes a new integration language to maintain |

Independent packages or externally supplied integrations are possible later
decisions, not part of the first release or prerequisites for the nine follow-ups.
Internal encapsulation prepares for that decision without promising a stable
external API now. Separate packages are not required merely because two sources
emit different metric schemas. Upstream SSoT already uses multiple enabled
integrations and jobs inside one app.

## References

### Public technical references

These explain the libraries and source APIs, not additional project requirements.

- [Prometheus query API](https://prometheus.io/docs/prometheus/latest/querying/api/)
- [SSoT configuration](https://docs.nautobot.com/projects/ssot/en/latest/admin/install/)
- [SSoT job and adapter model](https://docs.nautobot.com/projects/ssot/en/latest/dev/jobs/)
- [SSoT 4.6.1 native history models](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/models.py)
- [SSoT 4.6.1 execution and dry-run behavior](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/jobs/base.py)
- [SSoT 4.6.1 metadata initialization](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/contrib/adapter.py)
- [SSoT 4.6.1 native model writes](https://github.com/nautobot/nautobot-app-ssot/blob/v4.6.1/nautobot_ssot/contrib/model.py)
- [Prometheus timestamp function](https://prometheus.io/docs/prometheus/latest/querying/functions/#timestamp)
- [node_exporter address collector](https://github.com/prometheus/node_exporter/blob/v1.12.1/collector/netdev_common.go)
- [Infrahub Sync Prometheus adapter](https://github.com/opsmill/infrahub-sync/blob/76ab2b436a6f6b735aee4ef9363bb38f00f6c738/infrahub_sync/adapters/prometheus.py): related implementation, not a package dependency
