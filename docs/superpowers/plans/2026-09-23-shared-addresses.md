# Shared-address implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Import one native IPAddress with multiple verified Device-interface assignments without weakening source ownership or absence protection.

**Architecture:** Aggregate same-integration observations by native Namespace/host identity, retain immutable creator provenance, and reconcile each assignment independently. Aggregate lifecycle authority from current native relationships and proven native history; no additional schema.

**Tech Stack:** Nautobot 3.2.4, SSoT 4.6.1, Django ORM, DiffSync, uv.

**Spec:** `docs/superpowers/specs/2026-09-23-shared-address-design.md` and GitHub issue15.

## Global Constraints

- Prometheus API collection only; no exporter scraping, source writes or infrastructure changes.
- IP identity remains `(namespace_id, host)`; assignment identity remains `(device_id, name, namespace_id, host)`.
- Preserve first creator Device/JobResult metadata and reject foreign/manual ownership.
- No public fields, database models or ObjectMetadata schema changes.
- Missing metrics, failed collection, changed scope and missing native history are not disappearance.
- Existing native lifecycle, one-hour absence window, non-atomic roll-forward and Job failure reporting remain in force.

### Task 1: Native shared-address reconciliation

**Files:** modify `nautobot_ssot_prometheus/integrations/node_exporter/inventory.py`, `metadata.py`, `diffsync.py`; add focused private `shared_addresses.py` only if participant/lifecycle logic needs separation. Add `integration_tests/test_shared_addresses.py`; reuse `integration_tests/fixtures.py` without changing its existing callers. Update `README.md` and relevant ownership/lifecycle sections of `docs/superpowers/specs/2026-09-21-prometheus-ssot-design.md` to describe the same supported behavior. Do not restructure unrelated code.

**Interfaces:** Existing `prepare(integration, outcomes, job) -> InventoryPlan`, native DiffSync model identifiers, Job inputs, Binding and ObjectMetadata shapes stay unchanged. Internally separate the immutable creator Device from the currently eligible observing Devices. Per-IP interface candidates must carry `(device_id, name)`, not names alone. Existing `metadata.ownership(obj, integration_id, device_id)` must retain its strict Device semantics for Interfaces; validate IP creator authority separately at shared-IP call sites.

- [ ] Add a native test fixture with a second Device using the first fixture's DeviceType/Role/Location/Status, the same Namespace and integration, a distinct exact target, and its own binding ObjectMetadata. Build its CollectedBinding with `dataclasses.replace`, replacing the Binding and Target while keeping the literal shared address. RED assertions after applying both outcomes:

  ```python
  self.assertEqual(IPAddress.objects.filter(host="192.0.2.10").count(), 1)
  address = IPAddress.objects.get(host="192.0.2.10")
  self.assertEqual(IPAddressToInterface.objects.filter(ip_address=address).count(), 2)
  self.assertFalse(plan.held)
  ```

- [ ] Replace only cross-Device equality rejection with agreement checks for namespace/host, mask and parent. Retain disagreements and foreign records explicitly. Pick a deterministic creator for new IPs from eligible Devices, preserve existing creator markers, create native assignments for every eligible `(Device, interface)` pair. At write time lock affected Devices in stable order and validate current bindings, interface/IP ownership and parent identity. Do not weaken native uniqueness checks or adopt concurrent/manual records.
- [ ] Add native tests for unchanged repeat with reversed outcomes, second-Device addition without creator changes, incompatible masks, foreign IP/interface and recreated assignment rejection, failed endpoint writes, changed binding/ownership between plan and apply, and separate Namespaces holding the same address.
- [ ] Implement per-assignment disappearance using existing Device checkpoints and raw Prometheus absence evidence. Add native tests for one removed assignment while another Device still reports the IP, collection failure and changed scope retaining links. No global whole-run rollback.
- [ ] Aggregate shared-IP coverage and final absence using current assignments and proven native history, preserving schema. Test both links removed with complete evidence, delayed deprecation, reappearance with original IP ID, incomplete/missing native history retention, and removed/changed binding retention. A current positive observation may restore an owned IP even if another participant is incomplete; uncertainty must still appear in existing coverage/held reporting.
- [ ] Run focused native tests after each change; then existing native inventory/metadata/Job regressions and unit/lint checks once. Use uv, the existing disposable PostgreSQL/Redis and `--keepdb`; no live service access. Include exact RED/GREEN commands and summaries in the report.
- [ ] Update current supported-behavior documentation, self-review, commit with Codex attribution. Do not push, create PRs, merge or change the consumer repository; the parent owns delivery after review.

### Task 2: Source and consumer delivery

- [ ] Review Task1 against the spec and existing ownership/lifecycle regressions; fix findings before source PR delivery.
- [ ] Run exact-head GitHub CI and merge reviewed source; update the pinned commit through a Gitea consumer PR.
- [ ] Build and validate the immutable image through CI; promote through GitOps and verify the shared cluster IP's real assignments using the native SSoT Job and repeat.
