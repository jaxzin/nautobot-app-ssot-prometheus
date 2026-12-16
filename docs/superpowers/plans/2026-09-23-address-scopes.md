# Per-device address namespaces implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** Resolve each source address into its explicitly configured routing namespace without guessing or treating a mapping change as disappearance.

**Architecture:** Extend each Device binding with optional `address_scopes`. Each rule contains `interface_include`, `prefixes`, and `namespace_id`; both interface and CIDR must match. Keep namespace selection in the node_exporter integration and use the selected namespace throughout native identity, assignment, and lifecycle handling.

**Tech Stack:** Python 3.12, Nautobot 3.2.4, Nautobot SSoT 4.6.1, DiffSync 2.

**Spec:** The approved contract below supplements `docs/superpowers/specs/2026-09-21-prometheus-ssot-design.md`.

## Global Constraints

- Prometheus collects; this connector reads standard Prometheus APIs, never exporters directly.
- An absent `address_scopes` retains the current single `namespace_id` behavior and scope revision.
- With `address_scopes` present, select the unique matching namespace; never fall back to the top-level namespace. No match or multiple distinct matching namespaces produces a safe held reason.
- Rule fields are exactly `interface_include` (nonempty list of case-sensitive glob patterns), `prefixes` (nonempty list of canonical IPv4/IPv6 CIDRs), and `namespace_id` (UUID). An empty rules list selects no addresses. Null, malformed, and unknown fields are invalid bindings.
- Multiple matching rules for the same namespace are not ambiguous. Rule ordering does not express priority.
- Interface admission remains controlled by the existing top-level include/exclude rules. Loopback/link-local address exclusions remain unchanged.
- All namespace references must exist. Include the mapping in the scope revision; configuration edits cannot authorize absence based on the previous scope.
- Retain first-owner-wins, native per-record roll-forward, safe held reports, and existing cross-device address conflict protection. This feature does not adopt records or move existing IPs between namespaces.
- Preserve records and assignments outside the new mapping and surface coverage metadata. Missing or conflicting mappings must not deprecate an IP or remove a link.
- Do not add homelab identifiers to this reusable repository. No live writes, push, or merge in this task.

## Task 1: Resolve and reconcile scoped address namespaces

**Files:**
- Modify `nautobot_ssot_prometheus/integrations/node_exporter/bindings.py`: immutable rule parsing, namespace selection and revision.
- Modify `nautobot_ssot_prometheus/integrations/node_exporter/metadata.py`: validate all referenced namespaces.
- Modify `nautobot_ssot_prometheus/integrations/node_exporter/inventory.py`: use resolved namespaces for addresses, assignment identity, coverage, and absence eligibility.
- Modify `tests/test_bindings.py`, `integration_tests/test_metadata.py`, and `integration_tests/test_inventory.py`: real parser and native database behavior.
- Modify `README.md` and the referenced design spec: supported fields, complete synthetic example, holds, and mapping-change semantics.

**Interfaces:** Consumes binding JSON above and existing CollectedBinding address candidates. Produces existing native DiffSync models keyed by the resolved namespace. Internal helper names may be chosen to keep resolution and lifecycle checks shared.

- [ ] Write failing parser tests. Start with this input and independently expected namespace:

```python
scopes = [{"namespace_id": "00000000-0000-4000-8000-000000000004",
           "interface_include": ["br-*"], "prefixes": ["172.17.0.0/16"]}]
binding = Binding.from_dict(DEVICE, value(address_scopes=scopes))
# Resolving br-test / 172.17.0.1 selects UUID ...0004.
# Resolving eth0 / 172.17.0.1 is held, even though a top-level namespace exists.
```

Cover IPv6, wrong interface, wrong prefix, ambiguous distinct namespaces, overlapping rules selecting one namespace, unknown keys, invalid CIDR/UUID, empty rules, and unchanged behavior without rules. Rule edits must change the revision; reordering equivalent rules should not.

- [ ] Run `UV_CACHE_DIR=/private/tmp/nautobot-prometheus-uv-cache uv run --offline --no-sync pytest tests/test_bindings.py -q` and record the expected failures before changing production code.
- [ ] Implement parsing and selection. Use `ipaddress` and existing `fnmatchcase`; preserve sanitized BindingError codes. Validate referenced Namespace records in metadata loading.
- [ ] Add native failing tests using the existing `native_fixture`, `InventoryTests.plan/apply`, and real database. Verify two devices can create the same host IP in distinct namespaces, identical addresses in one namespace still hold, and one device imports addresses into two namespaces. Test missing namespace references, unmapped/conflicting addresses with no IP/link writes, read-only preview, and unchanged repeat.
- [ ] Test mapping edits against already owned native IPs and links. Old records outside scope must remain with coverage evidence, and an edited mapping must reset the absence checkpoint. Test retained links for ambiguous/unmatched mapping even with healthy historical absence evidence. Preserve existing ownership holds and source errors.
- [ ] Implement native routing consistently: source address grouping, namespace-scoped lookups, containing prefixes, old-record coverage, absent unassigned IP checks, and obsolete assignment eligibility. If an unassigned record lacks enough interface evidence to prove current scope, retain it rather than infer a namespace.
- [ ] Run focused native tests with disposable local PostgreSQL/Redis only:

```sh
UV_CACHE_DIR=/private/tmp/nautobot-prometheus-uv-cache \
NAUTOBOT_TEST_POSTGRES_PORT=55271 NAUTOBOT_TEST_REDIS_PORT=55282 \
NAUTOBOT_ROOT="$PWD/.native-test" PYTHONPATH="$PWD" \
uv run --offline --no-sync nautobot-server --config integration_tests/nautobot_config.py \
test integration_tests.test_metadata integration_tests.test_inventory --noinput --verbosity 1
```

- [ ] Update reference docs with a complete synthetic binding showing two namespaces, exact fields/defaults, and how holds appear. Describe current supported behavior, not development history.
- [ ] Run full unit/native suites once, Ruff check/format, and `git diff --check`; self-review and commit with Codex coauthor. Report RED/GREEN evidence, changed paths, and any unresolved concerns. Do not push.

## Deployment follow-through (controller-owned)

Review this connector change independently before pushing. The owning deployment repository separately supplies verified scopes and namespace/prefix prerequisites through CI. Its migration must preserve existing record identities and assignments; do not seed duplicate IPs as a substitute for migration. UniFi requires namespace-aware native identities/lookups and a namespace Job input before overlapping-address migration. Deploy a tested runtime digest through ArgoCD, run the existing SSoT workflow, inspect native held reports, and repeat against unchanged source data. No DNS/DHCP changes.
