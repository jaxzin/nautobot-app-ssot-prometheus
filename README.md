# Prometheus inventory for Nautobot SSoT

This Nautobot app imports node_exporter host, interface, and IP inventory through
Prometheus. It queries only the standard Prometheus HTTP API. It never contacts
exporter endpoints directly.

Operators use the native Nautobot SSoT diff, dry-run, Sync history, and
JobResult views. This connector adds explicit Device bindings, source ownership,
collection coverage, and a sanitized held-record artifact.

## Supported scope

| Component | Current contract |
| --- | --- |
| Python | Package metadata requires 3.12 or newer; CI tests 3.12 only |
| Nautobot | 3.2.4 |
| Nautobot SSoT | 4.6.1 |
| node_exporter | Host, interface, and IP metrics; no version matrix is established |
| Prometheus | `/api/v1/query` and `/api/v1/targets`; no version matrix is established |
| CI services | PostgreSQL 16 and Redis 7 |

The bundled node_exporter adapter is the only supported adapter. Adapter modules
are encapsulated inside the app; there is no external adapter SDK, entry-point
loader, or third-party plugin registration interface.

## Install from source

No package-index release or downloadable release artifact is published. Build a
wheel from a reviewed commit:

```sh
git clone https://github.com/jaxzin/nautobot-app-ssot-prometheus.git
cd nautobot-app-ssot-prometheus
git checkout REVIEWED_COMMIT_SHA
uv build
```

Replace `REVIEWED_COMMIT_SHA` with the full commit ID selected for the
deployment.

`dist/` contains a wheel and source archive. Add the wheel to the owning
deployment repository's Nautobot web and worker image build. Install and enable
it through that repository's CI process. Do not install it interactively into a
running Nautobot service.

Add both apps to the deployment's Nautobot settings:

```python
PLUGINS = ["nautobot_ssot", "nautobot_ssot_prometheus"]
PLUGINS_CONFIG = {
    "nautobot_ssot": {},
    "nautobot_ssot_prometheus": {
        "enable_node_exporter": True,
        "enable_node_exporter_host_facts": True,
    },
}
```

`enable_node_exporter` defaults to `False`. Enabling it registers
**node_exporter to Nautobot (via Prometheus)**. It does not run or schedule the
job. Unknown settings and non-boolean values are rejected. Startup does not
create database schema or inventory.

`enable_node_exporter_host_facts` independently defaults to `False`. It registers
**node_exporter host facts to Nautobot (via Prometheus)**. Enable either Job or
both; neither setting runs or schedules an import.

## Import host facts

The host-facts Job uses the same Device binding and Prometheus integration as
the interface Job. It updates only these Device fields:

| Device field | Source |
| --- | --- |
| Native `platform` | `node_os_info` label `name` |
| Native `software_version` | `node_os_info` label `version_id`, within that Platform |
| `host_cpu_threads` | Number of distinct CPU series in `node_cpu_seconds_total{mode="idle"}` |
| `host_memory_usable_bytes` | `node_memory_MemTotal_bytes`: OS-visible memory, not installed DIMM capacity |
| `host_architecture` | `node_uname_info` label `machine` |
| `host_kernel_release` | `node_uname_info` label `release` |

Provision four optional, Device-only native CustomFields through deployment CI:
`host_cpu_threads` and `host_memory_usable_bytes` are integers;
`host_architecture` and `host_kernel_release` are text. Also provision a
Device-only JSON MetadataType named `node_exporter host facts ownership`.
The normal binding MetadataTypes and referenced Namespace remain prerequisites.

This ownership type and its JSON keys are connector-defined policy stored in
native Nautobot ObjectMetadata. They are not built-in SSoT field ownership.
The import creates an unscoped record (`scoped_fields=[]`) containing exactly
`schema_version` (integer `1`), `integration_id`, `target_labels`,
`job_result_id`, and `field_paths`. The paths are `platform`,
`software_version`, `custom_fields.host_cpu_threads`,
`custom_fields.host_memory_usable_bytes`, `custom_fields.host_architecture`, and
`custom_fields.host_kernel_release`. Individual custom-field keys do not go in
native `scoped_fields`. Inventory values remain on the Device, not in metadata.

Run the host-facts Job with **Dry run** enabled, select the integration, and
review its native SSoT diff and `prometheus-held.json`. After a successful
preview, disable **Dry run** to apply. Missing Platform and SoftwareVersion
catalog records are created during apply only. Existing catalog attributes,
Device identity, classification, serial number, Purchase fields, Interfaces,
and IPAddresses are preserved.

All host metrics must be fresh, the target must be healthy, and its `cpu`,
`meminfo`, `os`, and `uname` collectors must report success. A stale or failed
observation retains the last good facts and fails the Job; independent hosts
can still update. Each host update and its ownership write share a short
transaction, not a whole-run transaction. Repeating unchanged data does not
update the Device or its ownership timestamp.

Pre-existing facts without a valid ownership record are held rather than
adopted, even when they equal the source. A conflicting field-scoped claim is
also held. Correct observed facts at the host; do not override them in Nautobot.

## Configure Prometheus access

Create a native `ExternalIntegration` through the owning deployment repository.
Use these values:

| Field | Requirement |
| --- | --- |
| Remote URL | Literal Prometheus base URL; no template, query, fragment, or URL credentials |
| HTTP method | Blank or `GET` |
| Headers | Empty |
| Timeout | Positive finite value |
| Verify SSL | Required for HTTPS |
| CA file path | Optional readable custom CA; HTTPS only |
| Extra config | Exactly one `auth_type`: `none`, `basic`, or `bearer` |

For `basic` or `bearer`, use verified HTTPS and attach a native SecretsGroup.
Basic authentication resolves `username` and `password` with `HTTP(S)` access.
Bearer authentication resolves `token`. Authentication over HTTP, unverified
HTTPS, URL credentials, redirects, inline authorization headers, and ambient
proxy or `.netrc` credentials are rejected.

Through the owning deployment repository and CI, grant the job actor the native
permissions required to view and run the Job, plus view access to the selected
`ExternalIntegration`. The connector checks that integration permission before
it resolves credentials or contacts Prometheus. The Prometheus identity needs
read-only HTTP GET access to `/api/v1/query` and `/api/v1/targets` only.

## Provision Nautobot prerequisites

The owning deployment repository and CI must supply these records before the
first preview:

- Each destination Device.
- The destination Namespace and containing Prefixes.
- Native `Active`, `Decommissioning`, and `Deprecated` statuses applicable to
  the inventory models.
- The `ExternalIntegration` and explicit Device bindings.
- These exact JSON MetadataTypes and content types:

| MetadataType | Content types |
| --- | --- |
| `node_exporter binding` | Device |
| `node_exporter ownership` | Interface, IPAddress |
| `node_exporter assignment ownership` | Interface |
| `node_exporter coverage` | Device, Interface, IPAddress |

The import validates these prerequisites. It does not create or repair them.

Attach one unscoped `node_exporter binding` ObjectMetadata record to each
verified Device. The JSON must identify the integration and Namespace, select
exactly one active Prometheus target, and declare the interface scope:

```json
{
  "integration_id": "11111111-1111-4111-8111-111111111111",
  "namespace_id": "22222222-2222-4222-8222-222222222222",
  "target_labels": {"job": "node", "instance": "192.0.2.10:9100"},
  "interface_include": ["eth*", "en*", "lo", "br0"],
  "interface_exclude": ["veth*"]
}
```

Replace the example UUIDs and labels with verified records. Every observed
interface must match an include or exclude rule. An unmatched interface is held
for review. A binding must match exactly one active target; the connector never
infers Device identity from a hostname, address, or MAC.

For a Device with more than one routing scope, add `address_scopes`. This
complete synthetic binding routes physical and bridge addresses separately:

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

Each rule requires exactly these three fields: a nonempty list of case-sensitive
interface glob patterns, a nonempty list of canonical IPv4/IPv6 CIDRs, and an
existing Namespace UUID. Both an interface pattern and a prefix must match.
All matching rules must select the same Namespace; order is not priority.
Top-level interface admission and loopback/link-local address exclusions still
apply. Every referenced Namespace and each imported address's containing Prefix
must already exist; the connector does not provision them.

Omitting `address_scopes` uses the top-level `namespace_id` for every eligible
address and preserves its scope revision. When present, the rules replace that
selection with no fallback. `[]` selects no addresses. Null, malformed rules,
unknown fields, and noncanonical CIDRs invalidate the binding. Unmatched or
conflicting mappings appear as `unmatched-address-scope` or
`ambiguous-address-scope` in `prometheus-held.json`; affected IPs and links are
not created or changed. Identical hosts in distinct Namespaces have separate
IPAddresses. Verified Devices in the same integration can share one IPAddress
in one Namespace, with an assignment to each eligible owned interface. All
observations must agree on mask and native parent; disagreements remain holds.

Mapping edits reset the Device's absence checkpoint. Equivalent rule reordering
does not. Existing IPs and links outside the mapping are retained with coverage
metadata (`namespace-outside-scope`, or an unresolved mapping reason). The
connector never migrates an existing IP between Namespaces. Provision and
deliberately migrate records through the owning deployment's CI before changing
bindings when existing identities must be reused; a newly observed identity in
another Namespace is eligible for creation, not adoption of the old record.
After an owned assignment is removed, native change history can establish the
former interface and allow the unassigned IP's normal `Deprecated` lifecycle.
This requires still-owned interfaces, matching current mappings, the same
Device coverage checkpoints, and historical evidence of every owned unlink.
Missing or ambiguous evidence retains the IP with
`missing-address-scope-interface` unknown coverage; those retained records may
need explicit operator retirement.

Prometheus must expose healthy `netclass` and `netdev` collector data plus
address information for bound targets. Missing metrics, stale samples, exporter
failure, or collector failure cannot prove that inventory disappeared.

## Preview the first import

1. Open **node_exporter to Nautobot (via Prometheus)** in Nautobot Jobs.
2. Select the `ExternalIntegration` in `integration`.
3. Leave native **Dry run** enabled and run the Job.
4. Require a successful JobResult and an empty `held` list in
   `prometheus-held.json`.
5. Review the native SSoT diff for the expected Interfaces, IPAddresses,
   assignments, and coverage records.

Dry run is the default. It records the native JobResult, Sync reporting, and the
sanitized review artifact, but does not change inventory, connector ownership,
coverage metadata, or schema.

An API submission can return HTTP 201 and later fail during execution. Treat the
final JobResult and `prometheus-held.json` as authoritative.

## Apply and verify

1. Disable **Dry run** only after the preview succeeds with no held records.
2. Run the Job and verify its final JobResult is successful.
3. Review the applied native SSoT diff, Sync history, and
   `prometheus-held.json`.
4. Run another preview against unchanged source data.
5. Verify the second preview has no eligible inventory writes.

Apply is per record, not all-or-nothing. A failed run can retain successful
independent writes. Fix the reported prerequisite or source condition, inspect
the retained state, and preview again before applying.

## Ownership and lifecycle

First owner wins. The connector creates and manages its own Interfaces,
IPAddresses, and assignments. It holds existing unowned records and records with
another source's ownership evidence; it never adopts them.

An IP's creator Device and creating JobResult remain immutable. Other verified
Devices in the same integration can add owned assignments without taking over
that creator marker. Interface ownership remains specific to its Device, and
each assignment retains its own native UUID provenance. Recreated manual links
are held. New shared IPs choose their creator deterministically from eligible
Device IDs.

Source-observed MAC addresses, MTUs, and prefix lengths are authoritative for
connector-owned records. Change those facts at the source. A manual Nautobot
override is not a supported exception and will be reconciled from fresh source
data. Administrator-managed interface type and manual lifecycle decisions are
preserved.

The connector never deletes Interfaces or IPAddresses. A confirmed
disappearance requires complete healthy history for at least one hour and at
least three successful scrapes in every required channel. Channels need not
have identical timestamps. A failed sample or a missed scrape in any required
channel restarts the hour; a gap exceeding 1.5 configured scrape intervals
counts as a missed scrape, allowing ordinary timestamp jitter. Eligibility
resumes only after a full hour of successful samples following that gap.
Every required channel must also have a sample no older than that same limit;
overdue trailing samples cannot authorize absence.
For example, with a 30-second interval, if the 10:00:00 enumeration sample is
missing and collection resumes at 10:00:30, absence cannot be confirmed before
11:00:30. Records and assignments remain intact while evidence accumulates.
Confirmed absence removes owned assignments, moves Interfaces to
`Decommissioning`, and later moves unassigned
IPAddresses to `Deprecated` when their current scope is established. Each
assignment requires absence evidence from its own Device. Final IP deprecation
requires no remaining assignments and complete evidence for every participant
proven by creator identity, native assignments and change history. Missing
history, failed collection, and removed or changed bindings retain the IP.
Coverage summarizes all participants; uncertainty is visible even when a healthy
Device still reports the IP. A current eligible observation can restore the
same IP to Active while another participant is incomplete.

## Review held records

`prometheus-held.json` has schema version 1 and contains `integration_id`,
`job_result_id`, `dryrun`, and `held`. Held entries contain only approved object
identifiers, reason codes, and remediation text. They exclude source bodies,
connection details, credentials, labels, URLs, and raw exceptions.

Common failures:

| Symptom or reason | Recovery |
| --- | --- |
| `integration-access-denied` | Grant native view access through the owning deployment repository and CI, then preview again |
| `target-resolution-failed` | Make the binding labels match exactly one active target |
| `missing-metadata-schema` or `invalid-metadata-schema` | Correct the four MetadataTypes and content types through the owning deployment repository and CI |
| `missing-prefix` | Add the containing Prefix to the bound Namespace through deployment CI |
| `ownership-conflict` | Resolve the record at its current owning source; do not force adoption in Nautobot |
| Collection or freshness failure | Restore healthy Prometheus/exporter collection; do not treat missing data as absence |

The Job is a singleton. Parallel loading is unsupported and fails before source
collection or inventory changes.

## Develop the app

See [CONTRIBUTING.md](CONTRIBUTING.md) for the uv environment, local checks,
native fixtures, architecture boundaries, and current release process.

## License

This project is licensed under the [Apache License 2.0](LICENSE).
