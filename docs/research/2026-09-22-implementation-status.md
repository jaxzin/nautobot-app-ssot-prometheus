# Prometheus connector implementation status

## Supported implementation

The repository contains an opt-in Nautobot app with two independently enabled
native SSoT Jobs: **node_exporter to Nautobot (via Prometheus)** and
**node_exporter host facts to Nautobot (via Prometheus)**. The app:

- Reads node_exporter host, interface and address metrics exclusively through the
  standard Prometheus query and active-target APIs.
- Uses explicit Device-to-target bindings and deployment-supplied Devices,
  Namespaces, Prefixes, statuses, MetadataTypes, and ExternalIntegration.
- Previews and applies connector-owned Interfaces, IPAddresses, assignments,
  lifecycle changes, and collection coverage through native SSoT.
- Supports per-Device address namespace scopes and shared IP assignments across
  bound Devices, preserving each assignment's ownership and collection history.
- Synchronizes native Device Platform and SoftwareVersion references plus four
  optional host-fact CustomFields, independently of network inventory.
- Keeps exporter-specific policy in the bundled node_exporter integration. No
  external adapter plugin interface exists.

Native SSoT supplies diff calculation, dry run, Sync history, and JobResult
reporting. Connector-defined metadata records binding, ownership, assignment
ownership, and collection coverage. Missing or failed collection does not prove
absence, and existing records are never adopted from another owner.

## Verification

The release review on 2026-10-24 verified a successful source CI run containing:

- 558 unit tests.
- 128 native Nautobot and SSoT integration tests with disposable PostgreSQL 16
  and Redis 7 services.
- Ruff lint and formatting checks.
- Wheel and source-archive builds.
- An installed-wheel import smoke test on Python 3.12.

The GitHub Actions workflow runs the same source, native, and package checks for
pull requests and pushes to `main`.

These checks use synthetic Prometheus inputs. They establish behavior in the
tested environment, not compatibility with every exporter version or production
fleet. Operators must provision the prerequisites and review a successful dry
run before applying inventory changes, as described in the README.

## Publication and release boundary

The source is licensed under Apache-2.0. Publish public source only from a new
single-root snapshot; do not include private development history in the public
branch. There is no tagged or packaged release. CI exercises Python 3.12 only,
with no coverage threshold or compatibility matrix. Production behavior and
full-fleet operation require deployment-specific verification.
