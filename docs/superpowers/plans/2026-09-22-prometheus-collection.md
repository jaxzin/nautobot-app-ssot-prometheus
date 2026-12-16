# Prometheus collection implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** Build the independently testable Prometheus transport and bundled node_exporter projection used by the Nautobot SSoT job.

**Architecture:** A shared HTTP transport retrieves standard Prometheus API data. The bundled node_exporter integration validates exact bindings and projects timestamped metrics into native inventory candidates. Neither component imports Django or writes inventory; the destination/job integration follows in a separate implementation unit.

**Tech Stack:** Python 3.12, requests, uv, pytest; deployment targets Nautobot 3.2.4 and SSoT 4.6.1.

**Spec:** `docs/superpowers/specs/2026-09-21-prometheus-ssot-design.md`

## Global Constraints

- Prometheus is the only collection endpoint. No exporter-direct, SSH, Kubernetes exec/proxy, or backing-store access.
- Exactly one active scrape target per Device binding. Never choose a first match or merge replicas.
- Query warnings hold all writes dependent on that result.
- Normal sample freshness is at most three target scrape intervals.
- No secrets, arbitrary response bodies, labels, or credential-bearing URLs in errors.
- New Interface type is `other`, except explicit protocol type 772 maps to `virtual`.
- Interface globs use case-sensitive, whole-name `fnmatchcase`; excludes win, unmatched is held.
- Loopback and link-local IP ranges are excluded; their eligible interfaces remain candidates.
- No inventory or schema writes in this unit.

## File responsibilities

`nautobot_ssot_prometheus/transport.py` owns validated connection settings, HTTP and API decoding. `integrations/node_exporter/bindings.py` owns device binding validation/selection. `integrations/node_exporter/projection.py` owns metrics-to-candidate interpretation. `integrations/node_exporter/history.py` owns pure historical absence evidence evaluation. Tests mirror those boundaries; package configuration belongs to the first deliverable.

### Task 1: Safe standard API transport

**Files:** Create `pyproject.toml`, `.gitignore`, `README.md`, `nautobot_ssot_prometheus/__init__.py`, `nautobot_ssot_prometheus/transport.py`, `tests/test_transport.py`.

**Interfaces:** Produce immutable `Connection(url: str, auth_type: str = "none", username: str | None = None, password: str | None = None, token: str | None = None, timeout: float = 30, verify_ssl: bool = True, ca_file_path: str | None = None)`, `PrometheusError(code: str)`, and `PrometheusClient(connection: Connection, session=None)`. Client methods: `query(expression: str, at: float) -> dict` returns validated API `data`, `targets() -> list[dict]` returns activeTargets. Credential fields must be excluded from repr. Session injection is internal/test-only; requests.Session is default. `close()` and context management release resources.

- [x] Write tests before transport code, including this happy path using an injected requests-like session:

```python
client = PrometheusClient(Connection("http://prometheus:9090/prom"), session=session)
assert client.query("up", 1000) == {"resultType": "vector", "result": []}
assert session.calls[0][0] == "http://prometheus:9090/prom/api/v1/query"
assert session.calls[0][1]["params"] == {"query": "up", "time": 1000}
```

- [x] Run `/opt/homebrew/bin/uv run --python 3.12 --with pytest --with requests pytest tests/test_transport.py -q`; record expected missing module failure.
- [x] Implement transport: absolute http/https literal URL, no userinfo/query/fragment/templates, preserve path prefix, finite positive timeout, no credentials with HTTP, require verify_ssl for HTTPS, explicit auth none/basic/bearer with no mixed/unused credentials. CA path must be readable. Set trust_env=False, permit no redirects, use explicit Accept header. Reject redirects, non-200, API failures, warnings, malformed envelopes/results, requests/JSON exceptions with safe stable codes only. Query supports vector and matrix envelopes; scalar/string are unsupported. Targets requires activeTargets list with dict members. Never expose response/error bodies or requests exception messages.
- [x] Test basic/bearer headers only sent via HTTPS; ambient netrc/proxies disabled; malformed/NaN timeout; URL credentials; prefix; redirect; warning; bad result; HTTP failure; secret-safe repr/errors. Use requests adapters or injected fake sessions, no live credentials.
- [x] Run focused tests and `git diff --check`; commit only Task 1 files with Codex attribution. Include exact RED/GREEN commands in implementation report.

### Task 2: Binding, target selection, and source projection

**Files:** Create `integrations/__init__.py`, `integrations/node_exporter/__init__.py`, `integrations/node_exporter/bindings.py`, `integrations/node_exporter/projection.py` under the app package; create `tests/test_bindings.py`, `tests/test_projection.py`.

**Interfaces:** `Binding.from_dict(device_id: str, value: dict) -> Binding`, `Binding.select(interface: str) -> str` (`included`, `excluded`, `unmatched`), `select_target(binding: Binding, targets: list[dict]) -> Target` where Target has labels and scrape_interval seconds; raise `BindingError(code)` on invalid/ambiguous input. `project(binding: Binding, target: Target, results: dict[str, dict], at: float) -> Projection` returns interfaces, addresses, held findings. Every required selector is paired with a timestamp selector key `<metric>:timestamp`; this keeps sample freshness distinct from instant-query evaluation time. `Projection` holds immutable candidate lists and safe reason codes; no raw source dictionaries escape as inventory payloads.

- [x] Add tests for valid UUID bindings, selector escaping, required patterns, exclusions precedence, zero/multiple target matches and malformed intervals.

```python
assert binding.select("eth0") == "included"
assert binding.select("veth1") == "excluded"
assert binding.select("unexpected0") == "unmatched"
```

- [x] Run `/opt/homebrew/bin/uv run --python 3.12 --with pytest --with requests pytest tests/test_bindings.py tests/test_projection.py -q` and observe expected missing implementation failure.
- [x] Implement exact label matching without hostname heuristics. Reject duplicate source labels/identity observations, invalid sample values or future/stale timestamps. Require fresh up=1 and netclass success; netdev failure holds address work but permits interfaces. Require nonempty unfiltered network_info enumeration. Interpret MAC from network_info address, optional integral MTU, loopback type only from protocol_type. Preserve absent optional values using None; malformed optional fields create field-specific holds without suppressing valid independent fields.
- [x] Address projection parses address_info address and integral netmask; preserves host bits, handles IPv4/IPv6, excludes loopback/link-local by actual ranges. No Prefix lookup occurs here. Unknown/missing interface observations hold dependent addresses. Scope rules and held findings stay deterministic.
- [x] Run focused tests, package test suite, `git diff --check`, and commit Task 2 files.

### Task 3: Raw-history absence predicate

**Files:** Create `nautobot_ssot_prometheus/integrations/node_exporter/history.py`, `tests/test_history.py`.

**Interfaces:** `confirm_absence(health: dict[str, list[tuple[float, float]]], presence: list[tuple[float, float]], eligible_since: float | None, now: float, scrape_interval: float) -> bool`. Health maps required up/collector channels to raw timestamp-value pairs. The caller supplies raw range vectors fetched with instant API range selectors. The predicate never writes state.

- [x] Add fixtures for three successful scrapes spanning 60 minutes, dense realistic scrapes, a failed collector within the window, stale final scrape, duplicated timestamps, scope reset, observed reappearance, insufficient history, and history gaps.

```python
assert not confirm_absence({"up": [(0, 1), (60, 1)]}, [], 0, 60, 60)
```

- [x] Run `/opt/homebrew/bin/uv run --python 3.12 --with pytest --with requests pytest tests/test_history.py -q` and record expected failure.
- [x] Implement conservative evaluation: finite times/values, every health channel=1, at least three distinct real samples per channel spanning at least 3600 seconds after eligible_since; no gap above three intervals; final sample fresh; presence in qualifying window cancels. A failure/gap resets the earliest usable window, not an unrelated target. No synthesized resampling timestamps or database fallback.
- [x] Run focused tests, full suite, and diff check; commit Task 3 files.

### Task 4: Bound collection orchestration

**Files:** Create `nautobot_ssot_prometheus/integrations/node_exporter/collection.py` and `tests/test_collection.py`.

**Interfaces:** `collect(client: PrometheusClient, bindings: Sequence[Binding], at: float) -> tuple[CollectedBinding, ...]`. Immutable CollectedBinding holds binding, resolved Target (or None when unresolved), and Projection. Caller supplies one integration's validated bindings and owns client lifetime. This function performs no inventory writes.

- [x] Write tests proving every metric uses an exact escaped selector and a paired timestamp selector at the same evaluation time, without following target scrape URLs.

```python
outcomes = collect(client, [binding], at=1000)
assert len(outcomes) == 1
assert outcomes[0].projection.interfaces[0].name == "eth0"
assert all(at == 1000 for _, at in client.queries)
```

- [x] Run `uv run --offline --python 3.12 --with pytest --with requests python -m pytest tests/test_collection.py -q`; record expected missing module error.
- [x] Implement one targets request, reject duplicate Device bindings and targets selected by multiple bindings. Reject mixed integration IDs. Query the six metrics from Task 2 plus their timestamp selectors. Catch only safe transport failures per query; append a stable query-specific hold and preserve independent candidate work. Failed targets lookup holds all bindings; no arbitrary labels, response bodies or exception strings become holds. A failed optional query is visible even though the missing optional metric preserves the existing field.
- [x] Test two independent targets where one collection fails, duplicate source binding, query warning, missing address query, invalid time, and target API failure. No live HTTP in unit tests.
- [x] Run collection and full suites, diff check, commit Task 4 files.

## Current integration

This collection unit is integrated into the bundled native SSoT app. The native
job, destination adapters, ownership, coverage, failure reporting, and held
artifact are implemented and covered by the unit and native integration suites.
Deployment still owns image pinning, source prerequisites, and full-fleet live
verification through CI; local tests and a limited single-Device import do not
complete those checks.
