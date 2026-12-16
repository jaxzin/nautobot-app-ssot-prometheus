# Shared addresses across bound Devices

This design specifies the node_exporter integration's representation of a shared address.

## Native representation

Two verified Devices can report `10.96.0.10/32` on their node-local DNS interfaces in the same cluster Namespace. Represent this as one native IPAddress and two IPAddressToInterface assignments. An isolated container engine using the same address in a different Namespace has a separate IPAddress.

The IP identity remains `(namespace_id, host)`. The assignment identity remains `(device_id, interface name, namespace_id, host)`. No public binding fields, external API, database model or ObjectMetadata schema are added.

## Authority and consistency

First-owner-wins applies between integrations and manual inventory, not between Devices belonging to the same integration. Preserve the IP's original creator Device and JobResult in its existing ownership marker. Validate that marker against the integration and real creator references; do not rewrite it to whichever Device is processed next. Interface ownership remains exact-Device ownership. Each assignment requires an owned interface, an IP owned by this integration, a current verified binding, and native assignment provenance.

All observations for one Namespace/host must agree on mask and resolve to the same native parent. Conflicts remain explicit holds. A foreign interface cannot supply write authority or assignments. Foreign IPs, manually recreated assignments and malformed provenance remain protected. A newly created shared IP gets one deterministic creator from eligible Device IDs; later runs preserve that choice regardless of input ordering.

## Presence and lifecycle

A current eligible observation can keep or restore the shared IP as Active. Other Devices with failed or incomplete collection retain their last-good assignments; that uncertainty does not negate a positive observation. Conflicting observations do not authorize mutation.

Remove only an obsolete source-owned assignment after that Device/interface passes the existing scope and source-confirmed absence checks. Keep the IP Active while another verified Device reports it, and never deprecate an IP with any remaining native assignment.

After the final owned link is removed, deprecation requires the existing absence window and valid collection evidence for every proven participant. Derive participants from native assignments, validated assignment provenance, original creator identity and native ObjectChange history. Changed or removed bindings, incomplete collection, missing history and uncertain provenance retain the IP; they are not proof of disappearance. Do not invent a participant cache or observation database. Reappearance reuses the same IP identity and native lifecycle rules.

Coverage metadata summarizes all proven participants: `covered` only when the relevant participation is covered; uncertainty wins over an exclusion; `outside-scope` only when all proven participation is intentionally excluded. Preserve the current coverage schema and reason categories. Positive source facts may still be reconciled when aggregate absence authority is unavailable.

## Delegated decisions

These recommendations were accepted under the administrator's instruction to choose recommendations automatically and record alternatives.

| Decision | Accepted | Alternatives and tradeoff |
| --- | --- | --- |
| S01 | One native IP with multiple assignments, preserving creator provenance | Per-Device Namespaces misrepresent shared routing; duplicate IPs violate native identity |
| S02 | Aggregate absence authority using existing native relationships and history | Creator-only absence can deprecate an address still used elsewhere; a new participant ledger adds schema and migration work |
| S03 | Retain inventory when history or collection cannot prove complete absence | Treating missing evidence as disappearance produces false lifecycle transitions; retaining uncertainty may require operator review |

## Verification

Native ORM/DiffSync tests must cover creation and unchanged repeat; reversed input order; adding a second Device to an existing owned IP; creator disappearance while another remains; final-link removal and eventual deprecation; incomplete collection; scope change; incompatible masks; foreign IP/interface rejection; write-time ownership/binding changes; and overlapping addresses in different Namespaces. The deployed Job must then show one shared cluster IP with assignments to the verified reporting interfaces.
