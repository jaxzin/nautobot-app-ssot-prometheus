# Prometheus inventory for Nautobot SSoT

Use this app to import host facts, network interfaces, and IP addresses into
Nautobot. The app reads `node_exporter` metrics from Prometheus. It does not
connect to the exporters.

Start with one existing Nautobot Device and one Prometheus target.
Use **Dry run** to see the proposed changes before you change inventory.

## Choose a Job

Nautobot Single Source of Truth (SSoT) shows the changes for each Job.
You can enable either Job or both Jobs.

| To import | Select this Job in Nautobot | Set this option to `True` |
| --- | --- | --- |
| Interfaces, IP addresses, and their assignments | **node_exporter to Nautobot (via Prometheus)** | `enable_node_exporter` |
| Operating system, CPU, memory, architecture, and kernel data | **node_exporter host facts to Nautobot (via Prometheus)** | `enable_node_exporter_host_facts` |

[Install the app](#install-from-source) · [Preview an import](#preview-the-first-import) · [Review held records](#review-held-records)

## Supported scope

| Component | Requirement |
| --- | --- |
| Python | 3.12 or later. Continuous integration (CI) tests only 3.12. |
| Nautobot | 3.2.4 |
| Nautobot SSoT | 4.6.1 |
| Prometheus | Read access to `/api/v1/query` and `/api/v1/targets` |
| `node_exporter` | A healthy target with the [metrics for your Job](#check-the-metrics) |
| CI test services | PostgreSQL 16 and Redis 7 |

The app supports only the supplied `node_exporter` adapter.
It has no interface for third-party adapters.
The project does not specify a range of supported Prometheus or
`node_exporter` versions.

## Install from source

Build the wheel from source with Git and uv. The project does not publish
packages or release archives.

Replace `REVIEWED_COMMIT_SHA` with the full ID of the commit you reviewed.

```sh
git clone https://github.com/jaxzin/nautobot-app-ssot-prometheus.git
cd nautobot-app-ssot-prometheus
git checkout REVIEWED_COMMIT_SHA
uv build
```

Check that `dist/` contains a wheel (`.whl`) and a source archive (`.tar.gz`).

Use your deployment repository and CI to install the wheel in the Nautobot
web and worker images. Do not install it in a running service.

### Enable the Jobs

Add the following entries to the Nautobot settings in your deployment
repository. Keep the settings for your other apps. This example enables both
Jobs.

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

Both options default to `False`. Use only `True` or `False`.
The app rejects unknown options and other values.

Deploy the images and settings through CI. Check that Nautobot lists each
Job that you enabled. Registration does not run or schedule a Job.
The app does not create a database schema or inventory at startup.

## Configure Prometheus access

Use your deployment repository and CI to create a Nautobot
`ExternalIntegration` for Prometheus.

| Field | Value |
| --- | --- |
| Remote URL | Use the Prometheus base URL, for example `https://prometheus.example.org`. Omit templates, credentials, query strings, and fragments. |
| HTTP method | Leave this field blank or select `GET`. |
| Headers | Leave this field empty. |
| Timeout | Use a finite number greater than zero. |
| Verify SSL | Enable this option for HTTPS. |
| CA file path | For HTTPS, you can specify a readable certificate authority file. |
| Extra config | Specify only `auth_type`. For example, use `{"auth_type": "none"}` for a server that needs no authentication. |

For authentication, use HTTPS with certificate verification.
Attach a Nautobot `SecretsGroup` to the integration.

| `auth_type` | Secrets to supply for `HTTP(S)` access |
| --- | --- |
| `basic` | `username` and `password` |
| `bearer` | `token` |

Do not put credentials in the URL or headers.
The app rejects redirects and authentication over plain HTTP.
It does not use proxy settings from the environment or credentials from
`.netrc`.

Give the Prometheus account read-only `GET` access to the two API paths in
[Supported scope](#supported-scope).
Give the Nautobot user permission to view and run the Job and to view the
selected integration. The Job checks access to the integration before it
reads credentials or contacts Prometheus.

### Check the metrics

Check that the target is active and healthy in Prometheus.
Check that the samples are current and that each collector reports success.

| Inventory | Collectors | Data to check |
| --- | --- | --- |
| Interfaces | `netclass` | `node_network_info`. The Job also reads `node_network_mtu_bytes` and `node_network_protocol_type` if available. |
| IP addresses | `netclass`, `netdev` | `node_network_info` and `node_network_address_info` |
| Host facts | `cpu`, `meminfo`, `os`, `uname` | [Host metrics and Device fields](#import-host-facts) |

## Provision Nautobot prerequisites

Use your deployment repository and CI to create the records below.
The Jobs check the records. They do not create or repair them.

1. Identify each destination Device and its Namespace.
2. For IP addresses, create the containing Prefixes in each destination Namespace.
3. Make sure the inventory models support the applicable statuses
   `Active`, `Decommissioning`, and `Deprecated`.
4. Create the JSON MetadataTypes in the table. Use the exact names and content types.
5. [Bind each Device to a target](#bind-a-device-to-a-target).
6. For the host facts Job, [configure the Device fields](#import-host-facts).

| MetadataType | Content types |
| --- | --- |
| `node_exporter binding` | Device |
| `node_exporter ownership` | Interface, IPAddress |
| `node_exporter assignment ownership` | Interface |
| `node_exporter coverage` | Device, Interface, IPAddress |
| `node_exporter host facts ownership` (host facts Job only) | Device |

### Bind a Device to a target

A binding tells the app which Prometheus target supplies data for a Device.
The app does not use a hostname, IP address, or MAC address to guess the
Device identity.

1. Find the UUIDs of the integration and the Namespace.
2. Select labels that identify exactly one active Prometheus target.
3. Replace the UUIDs and labels in this example. Adjust the interface patterns
   for the target.
4. Attach one `node_exporter binding` ObjectMetadata record to the Device.
   Leave the list of scoped fields empty.

```json
{
  "integration_id": "11111111-1111-4111-8111-111111111111",
  "namespace_id": "22222222-2222-4222-8222-222222222222",
  "target_labels": {"job": "node", "instance": "192.0.2.10:9100"},
  "interface_include": ["eth*", "en*", "lo", "br0"],
  "interface_exclude": ["veth*"]
}
```

The Job checks exclusions first. Patterns are case-sensitive.
Include or exclude every interface that the target reports.
For example, the rules above include `eth0` and exclude `veth0`.
If the target also reports `bond0`, the Job holds it for review because
no rule matches it.

For one Namespace, omit `address_scopes`. For multiple Namespaces, see
[Select a Namespace for each address](#select-a-namespace-for-each-address).

## Import host facts

Use the same binding and integration for both Jobs.
The host facts Job can update only the six Device fields below.

| Device field | Field type | Source |
| --- | --- | --- |
| `platform` | Native | `name` label of `node_os_info` |
| `software_version` | Native | `version_id` label of `node_os_info` for that Platform |
| `host_cpu_threads` | Integer | Count of distinct CPU series in `node_cpu_seconds_total{mode="idle"}` |
| `host_memory_usable_bytes` | Integer | `node_memory_MemTotal_bytes` (memory available to the operating system) |
| `host_architecture` | Text | `machine` label of `node_uname_info` |
| `host_kernel_release` | Text | `release` label of `node_uname_info` |

Create all four `host_*` CustomFields for Device only. Make the values
optional. Use the field types in the table.

When you apply changes, the Job creates missing Platform and SoftwareVersion
records. It preserves existing catalog attributes, Device identity,
classification, serial number, purchase data, interfaces, and IP addresses.

## Preview the first import

1. Open **Jobs** in Nautobot. Select the [Job](#choose-a-job) that you enabled.
2. In `integration`, select the Prometheus `ExternalIntegration`.
3. Keep **Dry run** enabled. This is the default.
4. Run the Job. Check that the final JobResult shows success.
5. Open `prometheus-held.json`. Check that `held` is an empty list (`[]`).
6. Review the proposed changes in the SSoT diff.
   For host facts, check the six Device fields.
   For network inventory, check interfaces, IP addresses, assignments, and coverage.

A dry run records the JobResult, Sync report, and review file.
It leaves inventory, ownership, coverage metadata, and the schema unchanged.

**Stop if the Job fails, the file is missing, or the Job holds a record.**

[Correct the problem](#review-held-records) and repeat the dry run.
An HTTP `201` response to an API request does not confirm that the Job
succeeded.

## Apply and verify

**A failed Job can leave some changes in place.** Each host update and its
ownership record share one transaction. Independent updates can succeed
even if another update fails.

1. Check that the preview succeeded and that you expect all the changes.
2. Select the same Job and integration. Clear **Dry run**.
3. Run the Job. Check the final JobResult, Sync history, SSoT diff, and
   `prometheus-held.json`.
4. Enable **Dry run** again. Run the Job with unchanged source data.
5. Check that the diff shows no more inventory changes.

If the Job fails, check which changes it applied. Correct the cause and
repeat the preview before you apply more changes.

## Review held records

The Job holds a record when it cannot safely apply a change.
Open `prometheus-held.json` and find the reason code for each record.

| Reason or symptom | Action |
| --- | --- |
| `integration-access-denied` | Give the Job user permission to view the selected integration. |
| `target-resolution-failed` | Correct the binding labels. Verify that they match exactly one active target. |
| `missing-metadata-schema` or `invalid-metadata-schema` | Check the four common MetadataTypes and their content types. |
| `invalid-host-facts-schema` | Check the host facts MetadataType and all four Device CustomFields. |
| `missing-prefix` | Create the containing Prefix in the selected Namespace. |
| `ownership-conflict`, `assignment-ownership-conflict`, or `host-facts-ownership-conflict` | Correct the record at its current source. Do not force the app to take ownership. |
| `unmatched-address-scope` | Check the interface pattern and the address prefix. |
| `ambiguous-address-scope` | Make sure all matching rules select the same Namespace. |
| `missing-address-scope-interface` | Check the previous assignments and change history before you retire the IP address. |
| Missing or old samples | Check the target, collectors, and Prometheus scrapes. Missing data does not prove that a record disappeared. |

Use deployment CI for changes to permissions, records, and settings.
Then repeat the preview. Run only one instance of each Job at a time.
The Jobs reject parallel loading before they collect data or change inventory.

The review file uses schema version 1. It contains `integration_id`,
`job_result_id`, `dryrun`, and `held`. Each held entry contains only
approved object identifiers, reason codes, and instructions.
The file excludes labels, URLs, credentials, connection details, source
responses, and raw exceptions.

## Select a Namespace for each address

If one Device uses multiple routing scopes, add `address_scopes` to its
binding. This example sends physical and bridge addresses to different
Namespaces.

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

For example, the Job selects the first Namespace for `192.0.2.10` on
`eth0`. It selects the second Namespace for `172.17.0.1` on `br-app`.

Each rule must contain exactly three fields.

| Field | Requirement |
| --- | --- |
| `interface_include` | Supply one or more case-sensitive interface patterns. |
| `prefixes` | Supply one or more IPv4 or IPv6 networks in canonical CIDR notation. |
| `namespace_id` | Supply the UUID of an existing Namespace. |

The interface name must match a pattern. The address must be in a specified network.
All matching rules must select the same Namespace. Rule order has no effect.
The top-level interface rules still apply. The Job excludes loopback and
link-local addresses.

| Value of `address_scopes` | Result |
| --- | --- |
| Field omitted | The Job uses the top-level `namespace_id` for all eligible addresses. |
| List of rules | The Job uses only these rules. It does not fall back to `namespace_id`. |
| `[]` | The Job selects no addresses. |
| `null`, an unknown field, or an invalid rule or network | The Job rejects the binding. |

If no rule matches, or if rules disagree, the Job holds the affected
addresses and assignments. It does not create or change them.

### Change a mapping

**The Job never moves an IP address between Namespaces.**

If you must reuse an existing record, migrate it through deployment CI
before you change the binding. Otherwise, the Job can create a separate
record for the same address in a different Namespace.

A change to the mapping restarts the check for missing inventory on that
Device. A change to rule order alone does not restart the check.
The Job keeps addresses and assignments outside the new mapping.
Coverage metadata shows `namespace-outside-scope` or the reason the Job
could not select a Namespace.

## Ownership and lifecycle

The app manages the interfaces, IP addresses, and assignments that it creates.
It holds existing records without ownership evidence and records that another
source owns. It also holds assignments that a user deleted and created again.

For records that the app owns, correct MAC addresses, MTUs, and prefix lengths
at the source. Fresh source data replaces manual changes to those values.
The Job preserves the interface type and manual lifecycle decisions that
administrators set.

### Host facts

The Job stores facts on the Device. It records ownership in one
`node_exporter host facts ownership` ObjectMetadata record per Device.
The app defines these rules. SSoT does not enforce them.

The record has `scoped_fields=[]`. Its JSON contains `schema_version`
(integer `1`), `integration_id`, `target_labels`, `job_result_id`, and
`field_paths`. The paths are `platform`, `software_version`, and the four
CustomField keys with the prefix `custom_fields.`.
Do not put individual CustomField keys in `scoped_fields`.

The Job holds existing facts without valid ownership evidence, even if the
values match Prometheus. It also holds facts if another source claims a
field. Correct observed facts on the host.

If a sample is too old or collection fails, the Job fails.
It keeps the last valid facts for that host. It can still update other hosts.
If the facts do not change, the Job leaves the Device and the ownership
timestamp unchanged.

### Shared IP addresses

Devices in the same integration can share an IP address in one Namespace.
All observations must agree on the mask and parent Prefix.
The Job holds conflicting observations.

For a new shared address, the Job uses the eligible Device IDs to select
the creator. The creator Device and original JobResult stay the same.
Each interface belongs to its Device. Each assignment has its own UUID.
Other Devices can add assignments without taking ownership of the address.

### Missing interfaces and addresses

The Job never deletes interfaces or IP addresses.
Before it confirms that an item is absent, it checks each required data
series for all of these conditions.

- Successful samples cover at least one hour.
- Each series has at least three successful scrapes.
- No gap exceeds 1.5 times the configured scrape interval.
- The latest sample is no older than 1.5 times that interval.

The series can have different sample times. A failed or missed scrape in
any required series restarts the hour. The Job keeps records and assignments
while it waits.

For example, assume a 30-second scrape interval. Prometheus misses the
10:00:00 sample and collects the next sample at 10:00:30.
The earliest time the Job can confirm absence is 11:00:30.

| Evidence | Action |
| --- | --- |
| A Device confirms that an assignment is absent. | The Job removes that owned assignment. |
| A Device confirms that an interface is absent. | The Job sets the interface status to `Decommissioning`. |
| No assignments remain and all participating Devices confirm absence in the current scope. | The Job sets the IP address status to `Deprecated`. |
| A Device reports the address again in its current scope. | The Job can restore the address to `Active` even if another Device has incomplete data. |

The Job uses the creator, assignments, and change history to identify all
participating Devices. Coverage includes each participant. A report from
one healthy Device does not clear uncertainty about another Device.

After the last assignment ends, the Job must verify each former interface
and each assignment removal in the change history. It checks interface
ownership, current mappings, and the coverage history for each Device.
If evidence is incomplete, the Job keeps the address. A failed collection
or a changed or missing binding can also prevent deprecation.
If the Job cannot identify the former interface, coverage remains unknown.
You may need to retire the address through deployment CI.

## Develop the app

See [CONTRIBUTING.md](CONTRIBUTING.md) for development setup, tests,
architecture, and package builds.

## License

The [Apache License 2.0](LICENSE) applies to this project.
