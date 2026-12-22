# Kubernetes

**Workload:** stateless `Deployment`; scale freely.

**Ports to declare**

| Name | Port | Protocol | Expose via Service? |
|---|---|---|---|
| `grpc` | `8080` | TCP (HTTP/2) | Yes — `frontend` dials `recommendation-service:8080` |

**Service DNS name expected by callers:** `recommendation-service` (`frontend`: `RECOMMENDATION_SERVICE_ADDR=recommendation-service:8080`). `email-service` also listens on `8080` — different Service, no clash.

**Startup dependency:** `product-catalog-service` is *not* needed to start, but is needed to serve. No init container required; readiness stays green even when the catalog is down, so consider an app-level readiness check if you want the pod pulled from endpoints during catalog outages (not currently implemented).

**Probes**

```yaml
readinessProbe:
  grpc: { port: 8080 }
  initialDelaySeconds: 3
  periodSeconds: 5
livenessProbe:
  grpc: { port: 8080 }
  periodSeconds: 10
  failureThreshold: 3
```

**Graceful shutdown:** `SIGTERM` (and `SIGINT`) is handled even as PID 1: the server stops accepting new RPCs, gives in-flight ones up to 2 s (`server.stop(2)`), flushes telemetry when it is on (bounded at 2 s, also when the collector is unreachable) and exits `0`. The worst case (4 s) fits the chart's `terminationGracePeriodSeconds: 5`. Measured: `docker stop` on the idle container returned in 0.29 s with exit code 0; running from source against a stub OTLP receiver, the final traces, metrics and logs batches arrived after `SIGTERM` and the process exited 0 (a test covers the unreachable-collector bound).

**Drain against the longest request:** the drain is 2 s (unchanged). The caller, the frontend, gives a recommendation call 3 s and ignores the answer after that, so a call the drain cuts off was nearly lost anyway; with a catalog that hangs, one call can run much longer (up to 2 s per catalog call, several in a row), and no drain would cover that. The chart's `terminationGracePeriodSeconds: 5` fits (2 s drain + 2 s flush) only while `preStopSleepSeconds` is 0. With the chart default preStop of 5 s the grace period must be at least 5 + 2 + 2 = 9 s: set `terminationGracePeriodSeconds: 15` (preStop + drain + flush + margin, proposal P1-10) before the preStop sleep is switched back on. The helm values are not part of this repository.

**Security context**

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  allowPrivilegeEscalation: false
  capabilities: { drop: ["ALL"] }
  readOnlyRootFilesystem: true   # verified in-cluster; no writable /tmp was needed
```

**Resources** — requests sized from measured idle usage in the test stack (see the chart's `values.yaml` for limits):

```yaml
resources:
  requests: { cpu: 100m, memory: 64Mi }
  limits:   { cpu: "500m", memory: 192Mi }
```

**Config / secrets:** none.

**Telemetry:** pushed, not scraped — OTLP/gRPC to Alloy (`global.monitoring.otlpEndpoint`), profiles to Alloy `:4040`. Metrics carry `job="recommendation-service"` and `instance=<pod>`; no scrape annotations or `ServiceMonitor` are needed.

**Helm chart:** [`platform-demo-helm/recommendation-service`](https://github.com/platform-boutique/platform-demo-helm/tree/main/recommendation-service) (built on the shared `platform-common` library chart). It ships with HA defaults — 2 replicas,
HPA, PodDisruptionBudget, topology spread, NetworkPolicy, restricted pod security context, probes and the full env contract (see Configuration) —
and was verified in the earlier local phase on a 3-node kind cluster (since deleted) under the `restricted` Pod Security Standard; it has not been verified on EKS yet.

**Deployment and admission policies:** Argo CD deploys the chart from `platform-demo-helm` (`envs/<env>/values/recommendation-service.yaml` pins the image digest; promotion is a pull request). In the cluster Kyverno enforces, for this service: pods named `app.kubernetes.io/name: recommendation-service` that run under the ServiceAccount of the same name (Cilium derives the network identity from that label), an image from this repository pinned by digest and signed by our release pipeline, a read-only root filesystem, resource requests and a memory limit, readiness and liveness probes and no API token. The Helm CI evaluates the rendered chart against these policies before merge; see [`platform-demo-helm/policies`](https://github.com/platform-boutique/platform-demo-helm/tree/main/policies).
