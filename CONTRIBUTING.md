# Contributing to Prometheus inventory for Nautobot SSoT

Use this guide to change the app without production Prometheus, Nautobot, or
credentials.

## Set up the development environment

CI uses uv 0.7.3, Docker with Compose, Git, and Python 3.12. Use those versions
to reproduce it exactly, then run:

```sh
uv sync --locked --python 3.12
```

The repository sets `tool.uv.package = false`. Sync installs the locked
dependencies but does not install the project. Unit tests import the checkout
through pytest's configured Python path.

## Understand the architecture

| Area | Responsibility |
| --- | --- |
| `transport.py` | Validated read-only Prometheus HTTP client and safe error codes |
| `native/connection.py` | Native ExternalIntegration and SecretsGroup mapping |
| `integrations/node_exporter/` | Binding, collection, projection, ownership, lifecycle, DiffSync, and Job policy |
| `apps.py` | Independent opt-in static registration of the bundled Jobs |
| `integrations/node_exporter/host_collection.py` | Pure, read-only host metric validation |
| `integrations/node_exporter/host_inventory.py` and `host_jobs.py` | Native six-field Device synchronization and Job orchestration |

Prometheus is the only source endpoint. Collection code must not scrape an
exporter, query a backing store, infer Device identity, or write source state.

The node_exporter adapter is an internal module, not an external plugin API.
There is no dynamic loader, entry-point group, manifest, or compatibility
contract for third-party adapters. A future adapter requires an explicit design
review, a contained integration package, static app registration, focused
fixtures, and end-to-end native tests.

Native Nautobot SSoT owns diff calculation, dry run, Sync history, and JobResult
reporting. Connector code owns binding validation, source ownership, assignment
ownership, collection coverage, and the sanitized held-record artifact. Keep
those responsibilities separate.

Host facts use native Device Platform and SoftwareVersion references plus four
Device-only CustomFields. Their ObjectMetadata type and JSON field paths are
connector-defined ownership policy, not native SSoT arbitration. Keep individual
custom-field paths out of native `scoped_fields`. Preview must not create catalog
records or metadata; apply locks the Device and rechecks its binding and ownership
inside a short per-host transaction. Preserve unrelated fields and all network
inventory. Native tests enable both Jobs; cold-start tests check each opt-in and
the disabled defaults without database access.

## Run the fast checks

Run the same source checks as CI:

```sh
uv run --locked --offline ruff check nautobot_ssot_prometheus tests integration_tests
uv run --locked --offline ruff format --check nautobot_ssot_prometheus tests integration_tests
uv run --locked --offline pytest -q
uv build
```

The unit suite uses synthetic request adapters and local data. It makes no live
Prometheus or Nautobot requests.

## Run the native Nautobot tests

The native suite uses real Nautobot and SSoT models. Only the Prometheus HTTP
boundary is replaced with controlled fixtures. PostgreSQL and Redis run in
temporary, loopback-only containers.

1. Start the services:

   ```sh
   docker compose -f integration_tests/compose.yaml up -d --wait
   ```

2. Read the assigned loopback ports:

   ```sh
   docker compose -f integration_tests/compose.yaml port postgres 5432
   docker compose -f integration_tests/compose.yaml port redis 6379
   ```

3. Export only the reported port numbers, then run the suite:

   ```sh
   export NAUTOBOT_TEST_POSTGRES_PORT=REPORTED_POSTGRES_PORT
   export NAUTOBOT_TEST_REDIS_PORT=REPORTED_REDIS_PORT
   export NAUTOBOT_ROOT="$PWD/.native-test"
   export PYTHONPATH="$PWD"
   uv run --locked --offline nautobot-server \
     --config integration_tests/nautobot_config.py \
     test integration_tests --noinput --verbosity 1
   ```

   Replace the two `REPORTED_..._PORT` values with the port numbers printed in
   step 2.

4. Remove the disposable services and volumes:

   ```sh
   docker compose -f integration_tests/compose.yaml down --volumes
   ```

`integration_tests/nautobot_config.py` refuses commands other than `test` and
requires explicit local port variables. Fixtures use documentation-only
addresses and synthetic credentials; do not add production exports, response
bodies, or copied configuration.

## Preserve safety and ownership

- Keep credentials out of fixtures, logs, exceptions, artifacts, and snapshots.
- Keep safe error and hold codes independent of URLs, labels, values, and remote
  response bodies.
- Treat missing, stale, or failed collection as unknown, not confirmed absence.
- Preserve first-owner-wins behavior and deployment-supplied prerequisites.
- Change source-observed facts at the source; do not add Nautobot override paths.

## Prepare a pull request

1. Add focused tests for each behavior change, including unsafe and partial
   failure paths.
2. Run the fast checks, native suite, and package build locally.
3. Update user documentation only for currently supported behavior.
4. Keep deployment configuration and private environment details out of this
   repository.
5. Record test commands, results, compatibility impact, and every deferred
   finding in the pull request or an owning-repository issue.

Pull requests run locked dependency installation, Ruff lint and formatting,
unit tests, the native Nautobot suite, a package build, and an installed-wheel
smoke test on Python 3.12. CI uses PostgreSQL 16 and Redis 7.

## Build and release state

`uv build` produces a wheel and source archive. The source archive includes the
dependency lockfile and both test suites so its contributor instructions remain
runnable. CI verifies the archive contents and installed wheel but does not
publish or retain release artifacts. No package-index publication, tag-based
release workflow, or compatibility matrix exists.

Do not publish from a workstation or imply that a source checkout is a released
package. Publish source only from the approved Apache-2.0 snapshot as a new
single-root public history; do not publish private development history. No
tagged release or package publication exists.
