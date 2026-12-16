# Automated design decisions for review

These decisions use the operator's authorization to select recommendations
without repeated approval prompts. They define the first node_exporter release;
they do not authorize new credentials, expanded network access, unrelated
resource changes, publication, or additional exporter implementations.

## Collection and identity

| ID | Decision | Reason and tradeoff |
| --- | --- | --- |
| A01 | Require exactly one active scrape target per binding; no replica merging | Explicitly selected by the operator. An ambiguous selector is held, not resolved by choosing the first target |
| A02 | CI owns host-to-target verification and invalidates bindings when replacing hosts | Standard network metrics do not prove immutable host identity. Do not invent a replacement detector or a custom identity collector. Undeclared target reuse can evade detection |
| A03 | Match interface globs case-sensitively against the complete name, using Python fnmatchcase semantics; require both lists | Reuses familiar glob behavior. Empty include selects nothing; no hidden include-all default |
| A04 | Require fresh up and relevant collector-success evidence; interface enumeration uses network_info; MAC and MTU remain optional | Separates collection health from individual field availability. Address collection is a deployment prerequisite, not inferred from a nonempty result |
| A05 | Use native Other for new interfaces unless protocol_type explicitly identifies loopback, which maps to Virtual | Avoid guessing bridge, bond, tunnel, or connector types from names or speed. Richer media mapping is not necessary to ingest interfaces |

## Ownership and inventory

| ID | Decision | Reason and tradeoff |
| --- | --- | --- |
| A06 | Record creator ownership in connector-defined JSON ObjectMetadata on Interfaces/IPAddresses; never adopt pre-existing unowned records | Uses supported metadata. Existing UniFi/Tailscale evidence is a conflict, not an invitation to normalize their schemas |
| A07 | Store assignment UUID provenance on its Interface using a separate metadata type | IPAddressToInterface disallows ObjectMetadata. Store ownership references only, not duplicate addresses or an alternative topology model |
| A08 | Keep one owning Device scope per imported IPAddress; hold cross-Device address collisions | A repeated address is not sufficient evidence of shared addressing. Existing Namespaces can separate routing scopes; the connector creates none |
| A09 | Use short per-record database transactions for the record and its provenance | Prevent an inventory write without ownership. The job remains non-atomic; completed record operations survive later failures |
| A10 | Check native status-change history before changing lifecycle status; hold if evidence is missing or an administrator intervened | Preserves administrator intent without inventing observed-fact overrides. Purged history can require lifecycle review, not takeover |

## Coverage and recovery

| ID | Decision | Reason and tradeoff |
| --- | --- | --- |
| A11 | Store current coverage in one connector-defined JSON metadata type, scoped by source instance | Native metadata views remain the operator interface; no new dashboard or observation database |
| A12 | Track only the current Device scope revision and eligible-since boundary in coverage metadata | Prometheus cannot know when a binding or query definition changed. This bounded checkpoint resets confirmation without per-object scrape counters or an observation ledger |
| A13 | Evaluate absence from raw range-vector samples through the standard query API | Distinct scrape timestamps, not repeated query times, establish the three-scrape/60-minute rule. Missing history or collection gaps hold absence changes |
| A14 | Fail a job for unresolved required bindings, selection, ownership, prerequisites, collection, validation, or writes; intentional exclusions and optional omissions alone do not fail it | Required work left unresolved must be visible. Successful independent writes are retained |
| A15 | Use a versioned, allowlisted prometheus-held.json artifact | Makes unresolved work machine-readable without exposing arbitrary labels, source bodies, or credentials |

## Connection and delivery

| ID | Decision | Reason and tradeoff |
| --- | --- | --- |
| A16 | Support explicit none, bearer, and basic authentication through ExternalIntegration and native SecretsGroup references | No OAuth refresh subsystem or static secret-valued headers. The homelab uses its approved internal endpoint without introducing a credential |
| A17 | Require certificate verification for HTTPS; reject credentials over HTTP, redirects, URL credentials, templated URLs, and unsupported native connection settings | Fail explicitly rather than silently ignore settings or leak credentials |
| A18 | Execute implementation in this task, using bounded implementation/review subagents and focused tests | Keeps work in this task without creating additional user-owned tasks or waiting for another execution-mode choice |
| A19 | Implement and review collection separately from native inventory writes | Keeps exporter parsing independent of Django and tests failure handling without changing live inventory; native SSoT integration and deployment remain required |
| A20 | Adapt the existing one-time CI repository-creation path for the private Prometheus app | Reuses the Tailscale app's provisioning pattern without manual repository creation or an ongoing repository reconciler; bootstrap source changes belong on Gitea, not its GitHub mirror |
| A21 | Initialize the private repository with a default branch, then deliver application code through a feature branch and pull request | Enables normal PR review and CI without publishing implementation directly to main. Preserve both the initialized repository history and the local implementation history; no force push |
| A22 | Return valid Device bindings alongside per-binding validation failures | A malformed metadata row must not discard independent valid bindings. The native job still reports required held work as failure |
| A23 | Preserve and hold a same-type metadata row owned by another Prometheus instance | Native validation forbids overlapping unscoped rows of one MetadataType on an object. An integration UUID inside JSON does not add native uniqueness scope; this release uses the native constraint without a custom multi-source storage layer |
| A24 | Keep node_exporter's native Job, metadata, inventory, and lifecycle policy inside its integration package | Implements the approved extraction boundary. App-level modules only register enabled integrations; generic connection and transport handling remain shared. No external adapter SDK or loader is introduced |
| A25 | Hide native parallel loading from the Job form and reject requests that enable it | Source and destination use one prepared snapshot. Preserve native request deserialization so unsupported input fails explicitly instead of being silently discarded |

## Review focus

The material limitations to review are A02 (deployment-verified identity), A08
(ambiguous shared addressing is held), A10 (history retention affects lifecycle
automation), and A12 (a small amount of connector-defined checkpoint metadata).
None is presented as automatic native SSoT behavior. The design specifies the
schemas and runtime acceptance checks; implementation must prove them before
the goal can be marked complete.
