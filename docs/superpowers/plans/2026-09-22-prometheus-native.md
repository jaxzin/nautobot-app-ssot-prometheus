# Native Prometheus SSoT implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Completed steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Run the approved node_exporter collection as a native Nautobot SSoT Job that previews and applies owned inventory changes.

**Architecture:** ExternalIntegration and native ObjectMetadata supply connection and binding configuration. The completed collection package supplies facts and absence evidence; native ORM/DiffSync models supply inventory operations and SSoT reporting. Each record operation uses a short transaction; the job is roll-forward, not all-or-nothing.

**Tech Stack:** Python 3.12, Nautobot 3.2.4, nautobot-ssot 4.6.1, DiffSync 2.x, PostgreSQL and Redis for native integration tests, uv.

**Spec:** `docs/superpowers/specs/2026-09-21-prometheus-ssot-design.md`

## Global Constraints

- Prometheus is the only collection endpoint; no exporter-direct access.
- Job name: `node_exporter to Nautobot (via Prometheus)`; `integration` selects ExternalIntegration; native `dryrun` defaults true; singleton job.
- Native Interface/IPAddress/assignment records only. Create no Device, Namespace, Prefix, custom inventory model, observation table, or schema during imports.
- Existing unowned/foreign-owned records are held. New records and ownership are atomic per record; no whole-job transaction.
- Inventory facts are source-owned. Optional absent fields preserve values. Administrator lifecycle choices and non-owned fields are preserved.
- Native metadata types and JSON schemas are exactly those in the spec's Resolved implementation contracts.
- Interfaces/IPAddresses are never automatically deleted. Confirmed obsolete owned assignment UUIDs may be deleted.
- Unresolved required work makes the native job fail without rolling back successful independent writes.
- All persistent deployment/configuration changes go through their owning repository and CI.

## Files and boundaries

`native/connection.py` translates native connection settings without a Django import dependency. Under `integrations/node_exporter/`, `metadata.py` validates/reads schema and owns locked metadata writes, `inventory.py` prepares native record operations and prerequisites, `lifecycle.py` evaluates native status history and source absence, `diffsync.py` supplies this exporter's models/adapters, and `jobs.py` orchestrates its native DataSource. App-level `jobs.py` and `apps.py` only assemble and register enabled integrations. Integration tests under `integration_tests/` use real Nautobot models and SSoT, with only source HTTP replaced by controlled fixtures.

### Task 1: Native ExternalIntegration connection mapping

**Status:** Complete and reviewed; 87 focused tests and the combined unit suite pass.

**Files:** Create `nautobot_ssot_prometheus/native/__init__.py`, `nautobot_ssot_prometheus/native/connection.py`, `tests/test_native_connection.py`.

**Interfaces:** `connection_from_integration(integration) -> transport.Connection`; use existing `PrometheusError` safe codes. Consume the native ExternalIntegration fields remote_url, extra_config, http_method, headers, timeout, verify_ssl, ca_file_path, secrets_group. Do not render any native Jinja fields.

- [x] Write boundary tests first. Removing rejection of unsupported settings must fail tests; wrong SecretsGroup access/secret type must fail credential-resolution tests. Test doubles model only the native settings/secret-provider boundary; transport Connection stays real.

```python
result = connection_from_integration(integration)
assert result.url == "http://prometheus:9090"
assert result.auth_type == "none"
```

- [x] Run `uv run --locked pytest tests/test_native_connection.py -q`; observe the expected missing implementation failure.
- [x] Validate extra_config is exactly a dictionary containing auth_type (`none`, `basic`, `bearer`), headers is empty, http_method is blank or GET, and native timeout/TLS/URL settings meet the transport contract. Empty native ca_file_path maps to None. `none` must have no SecretsGroup. Authenticated modes must have one and HTTPS. Resolve through native `get_secret_value(access_type="HTTP(S)", secret_type="token"|"username"|"password", obj=integration)`. Reject unsupported settings before resolving secrets. Never log inputs, call rendered-URL/header helpers, or leak secret-provider exceptions; raise `PrometheusError("secret_resolution_failed")` without retained exception context.
- [x] Test none/basic/bearer, exact native arguments, missing group, unused group, unknown settings, unsafe URLs/TLS before secret access, and secret-provider failures with synthetic markers absent from rendered traceback. Keep changes confined to these files.
- [x] Run focused tests, lint/diff check and commit with Codex attribution. Report RED/GREEN evidence.

### Task 2: Native schema, ownership and inventory operations

**Status:** Complete and reviewed through `78609cc`; native ORM/SSoT tests cover creation, ownership, lifecycle, independent failure handling, and the focused review corrections.

**Files:** `integrations/node_exporter/{metadata,inventory,lifecycle,diffsync}.py`, native database test fixtures and `integration_tests/test_inventory.py`. Runtime dependencies are pinned in pyproject.toml and uv.lock.

**Interfaces:** `validate_schema() -> dict[str, MetadataType]` reads four required JSON metadata definitions without creating any; `load_bindings(integration_id) -> BindingLoad` returns valid Device bindings and per-binding holds with schema/reference validation; `prepare(integration, outcomes, job) -> InventoryPlan` builds a source/destination snapshot. InventoryPlan exposes `source_adapter`, `target_adapter`, `held`, and `refresh()` for applied state. Native operations remain inside DiffSync model create/update/delete methods, not a second reconciliation loop.

- [x] Establish a local disposable PostgreSQL/Redis harness with isolated data and loopback-only ports. Never point tests at the homelab. Install pinned native dependencies using uv.
- [x] Add real-model tests: pre-provisioned schema validation, missing schema produces no writes, owned interface/IP/link create, repeat apply is unchanged, foreign/unowned collisions hold, missing Prefix holds IP/link but permits Interface. Use native `web_request_context` to prove ObjectChange attribution.

```python
before = (Interface.objects.count(), ObjectMetadata.objects.count())
plan = prepare(integration, outcomes, job)
plan.source_adapter.diff_to(plan.target_adapter)
assert (Interface.objects.count(), ObjectMetadata.objects.count()) == before
```

- [x] Implement ownership/create transactions, UUID-based assignment provenance, exact Namespace/longest-existing-Prefix lookup, dependency order Interface then IP then link, and write-time rechecks under locks. Catch/translate ORM errors before framework logs them. Preserve existing current fields for missing optional facts and administrator-managed values.
- [x] Implement coverage and lifecycle from the spec: condition-only metadata updates, scope eligibility checkpoint, failed collection resets, previously owned out-of-scope records retained and visible, native status-change provenance, three-scrape/hour absence evidence, no entity deletion, owned assignment removal and later unassigned IP deprecation. Use collection.history.confirm_absence; query raw range selectors through transport only.
- [x] Verify dry-run leaves inventory and metadata unchanged; manual statuses survive; returning importer-decommissioned entities reactivate; re-created links are not adopted; cross-Device addresses hold; uniqueness failures preserve prior successful operations. Commit after focused native tests pass.

### Task 3: Native DataSource and application registration

**Status:** Complete and reviewed. The combined suite passes 52 native tests and 340 unit tests. The repository workflow exercises both suites; broader live-import verification remains a delivery concern.

**Files:** Create apps.py, the app-level registration jobs.py, integrations/node_exporter/jobs.py, integration_tests/test_job.py and test_app.py; keep exporter-specific native policy modules within integrations/node_exporter and update their imports without changing behavior. Update README.md with the actual app interface and deployment prerequisites.

**Interfaces:** `NodeExporterDataSource(DataSource)` exposes the approved integration ObjectVar and native dryrun. App default `enable_node_exporter=False`; enabled app registers Job through native features. No startup schema mutation. Keep native SSoT Sync/diff/log execution and call native `Job.fail()` for unresolved required work.

- [x] Add failing native startup and Job tests, using the Task 2 fixture and source fixtures. Test dry-run and apply through actual DataSource behavior and the native job execution context, not only direct helper calls.

```python
job.run(integration=integration, dryrun=True)
assert Sync.objects.get(job_result=job.job_result).dry_run is True
assert Interface.objects.count() == initial_count
```

- [x] Wire preflight, one integration's collection, destination preparation, native diff/sync, safe held artifact, coverage refresh and partial-failure status. Restore modified structlog configuration after each job. Disable parallel source/destination loading where both use the same prepared snapshot. Never surround the whole job in transaction.atomic.
- [x] Verify actual failed native JobResult on required holds/write failure, successful independent writes retained, second run idempotence, dry-run no schema/metadata writes, disabled app does not register the importer and cold enabled startup does.
- [x] Run all unit/native integration checks, review the complete native integration, and commit it. Local tests alone do not finish the deployment goal.

## Delivery continuation

The app repository and CI checks exist. Deployment remains responsible for
pinning the app in the Nautobot image, supplying collection prerequisites, and
verifying repeated live reconciliation. A limited single-Device import is not a
substitute for full-fleet or release-readiness evidence.
