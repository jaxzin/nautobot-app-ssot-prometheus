# Deployment link-local usage check

Read-only evidence collected on 2026-09-22 UTC. This is a bounded snapshot, not a
fleet-wide traffic survey. No configuration, credentials, collectors, or packet
capture settings were changed.

## Finding

Link-local usage is not zero. The cluster runs NodeLocal DNS on `169.254.20.10`,
and its DNS request counters increased during observation. IPv6 link-local peers
also appear in a workstation's LAN neighbor cache. Deferring link-local IPAddress
records is an inventory-scope tradeoff, not a finding that these addresses are
unused or irrelevant.

## Live evidence

- The `kube-system/node-local-dns` DaemonSet had 10 ready instances. Its live
  Corefile binds DNS to `169.254.20.10`; the metrics port is 9253.
- Aggregate `coredns_dns_requests_total` counters were read through authenticated
  Kubernetes pod-proxy GET requests for the ten ready instances. All returned
  nonzero counters. Query names and packet contents were not collected.
- The Mac had IPv6 link-local addresses configured on multiple interfaces. Its
  `en0` neighbor cache contained 11 non-permanent link-local peer entries, with
  three marked as routers at the first count. Cache presence demonstrates
  discovered neighbors, not application-traffic volume or peer identity.
- The current Prometheus instant query returned no `node_network_address_info`
  series. That limits a fleet-wide address inventory from existing metrics; it
  does not establish absence of link-local addresses. Node-exporter target count
  was seven, which is not a complete household-device census.

### DNS request-counter samples

Counters are summed across DNS metric series within each pod. Sampling time is
the local Unix timestamp immediately before each metrics request.

| Node | First sample (epoch / requests) | Second sample (epoch / requests) | Observed increase |
| --- | --- | --- | --- |
| cluster-node-a | 1790050113 / 3,264,402 | 1790050124 / 3,264,440 | 38 in approximately 11 seconds, about 3.5 requests/second |
| cluster-node-b | 1790050114 / 3,050,038 | 1790050124 / 3,050,067 | 29 in approximately 10 seconds, about 2.9 requests/second |

These short samples confirm active service use; they are not daily averages,
unique-client counts, successful-response counts, or total homelab traffic rates.
Lifetime counters have different process start times and must not be compared as
equal-duration traffic totals. No requests were deliberately sent to the DNS
listener during this check; reads targeted its metrics endpoint.

## Design disposition

A deployment-owned follow-up tracks link-local inventory using NodeLocal DNS as
a concrete use case.

The approved first release excludes `169.254.0.0/16` and `fe80::/10` IPAddress and
assignment imports, preserving eligible Interfaces and their other addresses.
It reports intentional coverage exclusions and preserves any previously owned
excluded records. Revisit explicit address-scope mapping when collecting service
bindings or network-link topology. NodeLocal DNS supplies a concrete future use
case: the same address identifies a different local DNS endpoint on each node.

The check used read-only evidence and separated configuration, neighbor
observations, and measured counter changes. No infrastructure or collector
change is proposed by this finding.

Reference: [Kubernetes NodeLocal DNSCache](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/).
