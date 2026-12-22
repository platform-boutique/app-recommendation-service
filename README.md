# recommendation-service

A gRPC service that returns product recommendations for the platform-demo e-commerce platform. For each request it looks at the products the visitor is viewing, takes their categories (the catalog's departments), and returns up to 5 other products of those categories ranked by rating, then review count; with no usable input it returns the top-rated products of the whole shop. If the catalog cannot answer it falls back to random picks. It is stateless and is called only by `frontend`.

Part of the [platform-demo](https://github.com/platform-boutique) platform — microservices, observability (LGTM stack), GitOps (Argo CD), policy enforcement (Kyverno), infrastructure provisioning (Terraform) and an internal developer portal (Backstage). See the master `README.md` in the platform-demo root for the whole-system view.

## At a glance

| | |
|---|---|
| **Language / runtime** | Python 3.12 in the image (3.13 pinned for local dev), `grpcio` |
| **Image** | `mladenovskistefan/recommendation-service` |
| **Protocol / port** | gRPC (HTTP/2, plaintext) on `8080` |
| **Metrics** | Pushed over OTLP/gRPC to Alloy → Mimir every 15 s (no scrape endpoint). Dashboard names: `rpc_server_duration_seconds_{bucket,count,sum}`, `rpc_server_requests_total`, `rpc_server_active_requests`, `build_info`, `python_*` runtime metrics |
| **Health** | `grpc.health.v1.Health/Check` on `8080` — static `SERVING`, does **not** reflect catalog availability |
| **State** | None |
| **Depends on** | `product-catalog-service:3550` (`GetProduct`, `ListProductsFiltered`; `ListProducts` only for the random fallback) |
| **Called by** | `frontend` (`ListRecommendations`) |
| **gRPC reflection** | Enabled (`grpcio-reflection`, v1alpha): `grpcurl -plaintext localhost:8080 list` works without the proto files |

## API

Package `hipstershop`, service `RecommendationService` ([`proto/recommendation.proto`](proto/recommendation.proto)); health in [`proto/health.proto`](proto/health.proto). The proto also embeds the client definition of the `ProductCatalogService` calls this service makes (`ListProducts`, `GetProduct`, `ListProductsFiltered`); it is a copy of the catalog's proto with identical field numbers, additive changes only.

| Method | Request | Response | Behaviour |
|---|---|---|---|
| `ListRecommendations` | `{ string user_id, repeated string product_ids }` | `{ repeated string product_ids }` | Ranked recommendations, at most 5, see [Recommendation logic](#recommendation-logic). `user_id` is only logged. Catalog trouble does not reach the caller: the service falls back to random picks (below). Only if that fallback also fails → gRPC `INTERNAL` ("Failed to fetch product catalog.") |

The frontend then keeps at most 4 of the returned IDs and fetches each product from the catalog.

### Recommendation logic

`product_ids` are the products the visitor is looking at (the viewed product and/or the cart lines).

1. **Resolve.** Each distinct id (at most the first 10) is looked up with `GetProduct`. Ids the catalog does not know (`NOT_FOUND`) are skipped. The category of a product is its `department` (the catalog's `Category.id`, the same value the catalog's filter takes); products without one add no category.
2. **Candidates.** For every collected category the service asks the catalog for `ListProductsFiltered(department, sort=RATING_DESC, page_size=50)` and pages through at most 3 pages (150 products). If no category was collected (no ids, none resolved, or only products without a department) the "category" is the whole shop (empty department filter).
3. **Rank.** Candidates of all collected categories are merged, **every id in `product_ids` is removed (also unknown ones)**, and the rest is sorted by `rating` desc, `review_count` desc, product id asc. The first 5 ids are returned. The result is deterministic: same catalog state and same input give the same answer; `user_id` plays no part.
4. **Cache.** The candidate list of each category (and of the whole shop) is cached in memory for **60 s**, measured on a monotonic clock (`time.monotonic`; the host's wall clock can jump by tens of seconds). The `GetProduct` lookups are not cached. A failed fetch is never cached. The cache is per process (replicas do not share it), so a catalog change shows up after at most 60 s.
5. **Fallback.** If anything in steps 1-3 fails (catalog down, deadline of 2 s per call exceeded, an older catalog without `ListProductsFiltered`, any other error) the service logs one `WARNING` ("Ranked recommendations unavailable, falling back to random picks: ...") and answers with the **old behaviour**: `ListProducts`, remove the given ids, random sample of up to 5. The caller sees a normal response. Only when that old call fails as well does the caller get `INTERNAL`, as before.

Verified: unit/integration tests (88 when this was written, 140 on 2026-11-22, all green, `ruff check`/`ruff format --check` clean) and a container smoke test on a throwaway docker network against a fake catalog gRPC server (ranked answers for a viewed product, two categories, no ids and an unknown id; with the catalog stopped the cached whole-shop list kept answering and the uncached requests ended in `INTERNAL` because the random fallback needs the catalog too). The catalog-down random fallback with a *working* `ListProducts` is covered by the tests that run the real `server.py`; it was not run in a container, and nothing was run against the real compose catalog.

Edge cases: a category with no other product than the viewed one yields an empty list (there is no top-up from the whole shop); the 150-product limit per category means that in a larger category ties on rating at the page boundary are cut in the catalog's name order, not by review count.

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `PRODUCT_CATALOG_SERVICE_ADDR` | **Yes** | — | `host:port` (no scheme) of product-catalog gRPC. **The process exits at startup with `RuntimeError` if unset** |
| `CATALOG_TIMEOUT_SECONDS` | No | `2` | Deadline in seconds of EVERY product-catalog call: the ranking calls (`GetProduct`, `ListProductsFiltered`) and the `ListProducts` of the random fallback. A number from 0.1 to 30; unset, empty, not a number, `nan`/`inf` or out of range means 2 (a typo never removes the deadline). A fallback call that hits the deadline ends the RPC with `INTERNAL` ("Failed to fetch product catalog."). The value is logged in the `starting` line as `catalog_timeout_seconds` |
| `PORT` | No | `8080` | gRPC listen port |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | No | unset (telemetry off) | OTLP/**gRPC** endpoint for **traces, metrics and logs**: an absolute `http(s)://host:port` URL, e.g. `http://alloy.monitoring.svc.cluster.local:4317`. Telemetry is on only when this is a valid URL; empty or malformed means off (never a crash). The old `COLLECTOR_SERVICE_ADDR` and `ENABLE_TRACING` are no longer read |
| `OTEL_SDK_DISABLED` | No | — | `true` (trimmed, any case) forces everything off: telemetry and profiling, even with an endpoint set |
| `OTEL_LOGS_EXPORTER` | No | unset (logs pushed when telemetry is on) | `none` (any case) stops the OTLP **log** push; logs stay on stdout, traces, metrics and profiles are unchanged. Set it where a node agent collects stdout, so that no line is sent twice. `otlp` or empty pushes as before; any other value is named in the `telemetry` field of the `starting` line and the logs are pushed |
| `OTEL_METRIC_EXPORT_INTERVAL` | No | `15000` | Milliseconds between metric pushes |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | No | `grpc` (fixed) | Not read: the exporters are the OTLP/gRPC ones, built in code (`http/protobuf` is not supported). Listed because the standard names it |
| `OTEL_RESOURCE_ATTRIBUTES` | No | — | Extra resource attributes (`key=value,key=value`), read by the OpenTelemetry SDK and added to every signal. The service's own attributes (`service.name`, `service.version`, `service.namespace`, `deployment.environment`, `service.instance.id`) win over the same keys here (checked 2026-11-22) |
| `OTEL_TRACES_SAMPLER` / `OTEL_TRACES_SAMPLER_ARG` | No | SDK default (`parentbased_always_on`) | Read by the OpenTelemetry SDK, e.g. `parentbased_traceidratio` with `0.1` (checked 2026-11-22) |
| `OTEL_SERVICE_NAME` | No | `recommendation-service` | `service.name` — becomes the Prometheus `job` and the Loki `service_name`; keep the default, dashboards depend on it |
| `SERVICE_VERSION` | No | `dev` | `service.version` resource attribute, the `version` log field and the Pyroscope `version` tag |
| `SERVICE_COMMIT` | No | `unknown` | Commit id, logged once at start (`message: "starting"`); set it at deploy time |
| `DEPLOYMENT_ENVIRONMENT` | No | `local` | `deployment.environment` resource attribute and the Pyroscope `environment` tag |
| `LOG_LEVEL` | No | `info` | `debug`, `info`, `warning` (or `warn`) or `error`, case-insensitive; an unknown value means `info` |
| `PYROSCOPE_ADDR` | No | unset (profiling off) | Profiles use the Pyroscope SDK push protocol (**not** OTLP): an absolute `http(s)://` URL, e.g. `http://pyroscope:4040`, or Alloy. There is no default address; profiling is on only when this is a valid URL. Tags: `service_name`, `version`, `environment` |
| `ENABLE_PROFILING` | No | — | `0` forces profiling off even with `PYROSCOPE_ADDR` set; `1` alone starts nothing |

Notes:

- The catalog channel is created with `grpc.insecure_channel`, which connects lazily — the service starts fine even if the catalog is down; individual RPCs then fail and the service answers from the random fallback. Every catalog call, the random fallback included, has the deadline `CATALOG_TIMEOUT_SECONDS` (default 2 s).
- Telemetry is **pushed**, not scraped: traces, metrics and logs share one OTLP/gRPC endpoint (Alloy); profiles go to Pyroscope (via Alloy). `service.instance.id` is the pod hostname, so replicas stay distinct in Mimir.
- The former Prometheus endpoint (`METRICS_PORT`) no longer exists. Logs go to stdout as JSON lines and, with telemetry on, are additionally exported over OTLP with trace ids, unless `OTEL_LOGS_EXPORTER=none`. Everything that goes through Python's `logging` is one JSON line on stdout: the service's own logger, warnings and errors of libraries (the exporters' retry messages, rate limited to one per minute per text; debug and info of libraries are dropped), `warnings.warn`, uncaught exceptions (also in threads) and unraisable exceptions. A traceback is the string `stack` inside the object (the last 8000 characters), the one-line summary stays in `error`.
- With every telemetry variable unset the service starts with telemetry and profiling off: the OTel SDK and exporters are not even imported, the RPC metric instruments are API no-ops, and the startup lines are `Connecting to productcatalog at …` and `{"message":"starting", ... "telemetry":"telemetry off, profiling off"}` (the lifecycle test runs the real server and checks them; not re-checked in the image).
- With an endpoint set but no reachable collector, the exporters' retry errors are JSON lines on stdout (warnings, at most one per minute per text) and the service keeps serving.

## Container image

Multi-stage [`Dockerfile`](Dockerfile):

| Stage | Base | What happens |
|---|---|---|
| builder | `python:3.12-alpine` | installs `g++`/`linux-headers`, `pip install -r requirements.txt` (fully pinned), **compiles the protos** with `grpc_tools.protoc` into `generated/` and patches the relative import in `recommendation_pb2_grpc.py` |
| runtime | `python:3.12-alpine` | copies site-packages, generated stubs (`/app/src/generated`), `src/`; runs as `10001:10001` |

- **Entrypoint:** `python src/server.py` (working dir `/app`).
- **User:** numeric `USER 10001:10001` (`appuser`/`appgroup`, created with these fixed ids; `id` in the container prints `uid=10001(appuser) gid=10001(appgroup)`). Build args `SERVICE_VERSION` (default `dev`) and `SERVICE_COMMIT` (default `unknown`) set the OCI labels `version`/`revision` (plus `source`, `licenses=Apache-2.0`) and the ENV of the same names.
- **Environment:** `GRPC_VERBOSITY=NONE` keeps gRPC's C core text lines off stderr (see Observability); `PYTHONUNBUFFERED=1`; `SERVICE_VERSION` and `SERVICE_COMMIT` from the build args.
- **EXPOSE:** `8080` only.
- **Docker `HEALTHCHECK`:** exec form (no shell): Python `grpc.channel_ready_future` against `localhost:$PORT`, 8080 when `PORT` is unset or empty.
- **Image size:** 179 MB uncompressed (`docker images`, local build on 2026-11-22; the earlier ~41 MB figure was not re-measured and is probably the compressed registry size).
- **Reproducibility:** the image installs from the fully pinned `requirements.txt` (compiled from `requirements.in` with `uv`), so transitive versions no longer float between builds. The lock was not regenerated in this change.
- **Build context:** [`.dockerignore`](.dockerignore) keeps `.git`, tests, docs, caches and locally compiled stubs out of the context.
- The generated stubs are not in git; they only exist after the Docker build.

## Kubernetes deployment notes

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

## Observability

| Signal | Implementation | Destination |
|---|---|---|
| **Traces** | OpenTelemetry SDK, `GrpcInstrumentorServer` and `GrpcInstrumentorClient` (so the catalog call is a child span), OTLP/gRPC exporter (`BatchSpanProcessor`); only when telemetry is on | Alloy `:4317` → Tempo |
| **Metrics** | Hand-rolled RPC instruments, `PeriodicExportingMetricReader` over OTLP/gRPC every 15 s (replaces the Prometheus reader) | Alloy → Mimir |
| **Logs** | Python `logging` with an own stdlib JSON formatter (`src/logsetup.py`) to stdout (always; also the warnings and errors of libraries and the process, through a JSON handler on the root logger; a traceback is the `stack` string of the same object) **and** an OTel `LoggingHandler` on the service logger only (OTLP/gRPC, with trace ids; only when telemetry is on and `OTEL_LOGS_EXPORTER` is not `none`) | Alloy → Loki |
| **Profiles** | `pyroscope-io`, tags `service_name`, `version`, `environment`; only when `PYROSCOPE_ADDR` is a valid URL | Alloy `:4040` → Pyroscope |

Metric names: `rpc_server_duration_seconds_{bucket,count,sum}` (buckets 1 ms … 10 s; the unit `s` yields `_seconds`), `rpc_server_requests_total`, `rpc_server_active_requests` (labels `rpc_system`, `rpc_service`, `rpc_method`, `rpc_grpc_status_code`). `build_info{service,version,commit}` is always 1 (version and commit from `SERVICE_VERSION` / `SERVICE_COMMIT`, `dev` / `unknown` when unset). Runtime metrics (standard library only): `python_process_resident_memory_bytes`, `python_process_cpu_seconds_total`, `python_process_uptime_seconds`, `python_process_open_fds`, `python_threads`, `python_gc_collections_total{generation}`, `python_gc_objects_collected_total{generation}`. Each stdout line is one valid JSON object (quotes and newlines, e.g. in gRPC error texts, are escaped; a test asserts this) with `timestamp` (RFC3339 UTC, milliseconds, e.g. `2026-11-13T10:00:00.123Z`), `severity` (`debug`, `info`, `warning`, `error`), `message`, `service`, `version`, `trace_id` and `span_id` (hex, only while a span is active, never empty or zero) and `error` (string, on errors). The former keys `name` and the epoch-float `timestamp` are gone. There is no `request_id` (this service has none). `LOG_LEVEL` sets the level. The `user_id` of a request is not logged (the frontend sends an account id or a session id there). Uncaught exceptions, also at import time or in a thread (e.g. `PRODUCT_CATALOG_SERVICE_ADDR` unset), are one JSON line (`message: "uncaught exception"`, `error`) and exit code 1, no traceback on stdout.

**What the code cannot make JSON.** gRPC's C core writes its own text lines to stderr (for example `E1204 ... add_port.cc:83] Failed to add port to server` when the port is taken). The image sets `GRPC_VERBOSITY=NONE`, so they are gone and the same failure is only the JSON line (`RuntimeError: Failed to bind to address ...`, with its traceback in `stack`). The error text still says "set GRPC_VERBOSITY=debug to see detailed error message": set that variable on a container to get the C core's lines back when debugging. Outside the image (`python src/server.py` on a workstation) the variable is not set and the lines stay. A crash inside the C core (SIGSEGV, SIGABRT) writes nothing in JSON; the node collector and the restart count show it.

Trace correlation: the handler runs inside the gRPC server span, so its log lines (and the ones of the catalog client call, which is a child client span) carry that span's `trace_id`/`span_id`; an incoming `traceparent` from the frontend continues the same trace (tested in-process with an in-memory exporter). With telemetry off there are no spans and no ids. Metrics stay OTLP-pushed RPC metrics; there is no scrape endpoint on purpose (the Go services serve `/metrics` on 9090, this service delivers RED metrics over OTLP). Resource attributes on every signal: `service.name`, `service.version`, `service.namespace=everly`, `deployment.environment`, `service.instance.id`.

Every series carries `job="recommendation-service"` (from `service.name`) and `instance=<pod name>` (`service.instance.id`), which is what the Grafana dashboards select on. Logs land in Loki with `service_name="recommendation-service"` and trace/span ids, so a log line links to its trace.

## Running locally

Requirements: Python 3.12 (what the image runs; `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt -r requirements-dev.txt`) or 3.13 (`.python-version`, what the lock was compiled for), Docker, a running `product-catalog-service` (or any gRPC stub on the configured address), [`grpcurl`](https://github.com/fullstorydev/grpcurl).

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt

# generate the gRPC stubs (what the Dockerfile does) — required before running from source
mkdir -p src/generated && python -m grpc_tools.protoc -I proto \
  --python_out=src/generated --grpc_python_out=src/generated proto/recommendation.proto
touch src/generated/__init__.py
sed -i 's/^import recommendation_pb2 as recommendation__pb2/from . import recommendation_pb2 as recommendation__pb2/' src/generated/recommendation_pb2_grpc.py

PRODUCT_CATALOG_SERVICE_ADDR=localhost:3550 python src/server.py
pytest                        # tests (pytest.ini sets pythonpath=src)
# tests/test_lifecycle.py compiles the proto into a temp dir itself (needs grpcio-tools from requirements.txt), starts
# the real server with every telemetry variable unset, checks the JSON log lines and that SIGTERM exits 0
# tests/test_ranking.py compiles the proto too and runs the ranking against a fake catalog gRPC server (tests/catalog_fake.py),
# in-process and with the real server.py in a subprocess (ranking, exclusion, paging, 60 s cache, fallback)

docker build -t recommendation-service .
docker run --rm -p 8081:8080 \
  -e PRODUCT_CATALOG_SERVICE_ADDR=host.docker.internal:3550 recommendation-service
```

### Manual gRPC testing (reflection is on; `-proto` also works)

```bash
grpcurl -plaintext -proto proto/recommendation.proto \
  -d '{"user_id": "u1", "product_ids": ["OLJCESPC7Z", "66VCHSJNUP"]}' \
  localhost:8080 hipstershop.RecommendationService/ListRecommendations

grpcurl -plaintext -proto proto/health.proto localhost:8080 grpc.health.v1.Health/Check
```

## Develop

Requirements: Python 3.12 (what the image runs) or 3.13 (`.python-version`), [uv](https://github.com/astral-sh/uv) for the virtualenv, Docker for the image, Python 3.12 for the docs check. The commands below are the ones the shared pipeline (`platform-demo-workflows`, `service-ci-python`) runs, so a failure can be reproduced without pushing. Setup: `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt -r requirements-dev.txt` (the venv for the table below was made outside the repository). `Running locally` above has the run commands.

| Step | Command | Result on 2026-11-22 |
|---|---|---|
| Format and lint | `ruff format --check . && ruff check .` (the shared pipeline installs ruff with the version it pins) | run (ruff 0.17.0, the pinned CI version, from a separate venv): all checks passed, 28 files already formatted |
| Unit tests | `pytest` (`pytest.ini` sets `pythonpath=src`; the tests that need stubs compile the protos into a temp dir). `pytest --cov=src` prints coverage (pytest-cov is a dev dependency, report only) | run: 140 passed, coverage 75% (`ranking.py` 100%, `server.py` 67%, `telemetry.py` 52%); `tests/test_lifecycle.py` 5 more times in a row: 43 passed each time |
| Proto stubs | the `grpc_tools.protoc` command in Running locally (what the Dockerfile does) | run by the image build (and by the test suite in a temp dir) |
| Security scan | `bandit -r src/ -c pyproject.toml` | run (bandit 1.9.4 from a separate venv): exit 0, no issues |
| Dependency audit | `pip-audit -r requirements.txt` | run (pip-audit 2.10.1): no known vulnerabilities found |
| Image | `docker build --platform linux/amd64 -t platform-demo/recommendation-service:local .` | run: built, 179 MB, user `10001:10001`, exec-form HEALTHCHECK healthy; `grpcurl list` shows `RecommendationService`, `Health` and reflection; `docker stop` with the OTLP and Pyroscope addresses pointed at an address that never answers: 2.4 s, exit 0 |
| Image scan | `trivy image --severity CRITICAL,HIGH --exit-code 1 platform-demo/recommendation-service:local` | run (Trivy 0.76.1): exit 0, no CRITICAL or HIGH findings |
| Secret scan | `pre-commit run --all-files` (`.pre-commit-config.yaml`, gitleaks) or `gitleaks git --redact` | run with the gitleaks binary of the pre-commit cache (`gitleaks git --redact`, full history, 65 commits): no leaks found |
| Workflow lint | `actionlint` | not run in this bundle (only the two `uses:` pins of the callers changed; run on 2026-11-21 for the earlier version: no findings) |
| Docs | `mkdocs build --strict` (mkdocs 1.6.1 + mkdocs-techdocs-core 1.7.1, Python 3.12 venv) and the link check `python3 -I tools/check-md-links.py .` from `platform-demo-workflows` (relative links in `README.md` and `docs/`) | run, both passed (12 relative links, 0 broken) |
| Whole shop | `local/up.sh`, `local/smoke.sh` (the local compose stack of the workspace, not part of this repository) | run with this image: `SMOKE PASSED` three times in a row (87 steps each); the product pages of the first four products show the recommendations section with 4 products |

**Run again on 2026-12-22 for the log changes:** `ruff format --check .` and `ruff check .` passed (ruff 0.15.9); `pytest --cov=src` 161 passed (coverage 76 %: `logsetup.py` 91 %, `server.py` 67 %, `telemetry.py` 53 %); `bandit -r src/ -c pyproject.toml` no issues; `pip-audit -r requirements.txt` no known vulnerabilities; `mkdocs build --strict` and the link check passed (13 relative links, 0 broken); `trivy image --severity CRITICAL,HIGH` on the new image: exit 0 (a local copy of the vulnerability database). With the image, a Loki and an Alloy container (the OTLP logs go to Loki, traces and metrics are only counted) and a fake catalog: the same traffic gave 9 log records in Loki without the setting and 0 with `OTEL_LOGS_EXPORTER=none`, while the traces and metrics still arrived. `local/check-logs.py` on the container (startup, traffic, 45 s without a collector, an uncaught exception in a thread and in the main thread, a taken port): every rule passes; the same scenarios on `main` failed the `json` rule with the exporters' retry lines (12 lines on stderr) and the `E... add_port.cc` line. Not run: a node-level collector, the whole-shop smoke test.

## Project structure

```
├── src/
│   ├── server.py        # gRPC server (10-thread pool), RecommendationService + Health servicers, catalog client stub, random fallback, JSON logs, SIGTERM
│   ├── ranking.py       # category/rating ranking, 60 s monotonic-clock cache of the catalog category lists
│   ├── telemetry.py     # telemetry contract, resource attributes, OTel traces/metrics/logs (server + client instrumentation), Pyroscope, bounded shutdown
│   ├── logsetup.py      # JSON log formatter (shared field set, trace ids, `stack`), LOG_LEVEL, root handler for library lines with a repeat filter, JSON excepthooks
│   ├── generated/       # protoc output (git: only __init__.py; real stubs are built in Docker)
│   └── __init__.py
├── proto/               # recommendation.proto, health.proto
├── requirements.in / requirements.txt / requirements-dev.txt
├── pyproject.toml / pytest.ini / .python-version / .trivyignore
├── Dockerfile / .dockerignore
└── docs/                # TechDocs pages (mkdocs.yml in the root), docs/adr/ = decisions
```

## Verification status (observability step 3, 2026-11-13; final bundle 2026-11-22)

| What | Result |
|---|---|
| `uv venv --python 3.12` (3.12.3), `uv pip install -r requirements.txt -r requirements-dev.txt`, stubs generated into `src/generated`, `pytest` | 130 passed. New: env matrix (endpoint, Pyroscope, resource attributes), log golden line and trace ids (in-process gRPC server with an in-memory exporter), JSON startup failure, malformed endpoint does not crash |
| `uvx ruff check .` and `ruff format --check .` | clean |
| Rollout prep 2026-11-14, merged head (origin/main merged in): same venv recipe, `pytest`; `ruff check .` / `ruff format --check .`; `docker build` (image runs as `10001:10001`, then removed) | 130 passed; ruff clean; build ok |
| Final bundle 2026-11-22 | see the Develop table above: pytest, ruff, bandit, pip-audit, image + Trivy, gitleaks, docs build and the whole shop (smoke 3 times) were run |
| NOT run | Tempo/Loki/Mimir/Pyroscope queries, telemetry ON against a real collector (only an unreachable one: shutdown and exit were measured), more than one replica |

## Known limitations

- Ranking uses only categories, ratings and review counts; `user_id` is not used and nothing is personalised.
- A category with no other product than the viewed one yields no recommendations (no top-up from the whole shop). At most 150 products per category are considered.
- The category cache is per replica and lives 60 s; changes in the catalog appear after at most that long.
- The random fallback still fetches the whole catalog (`ListProducts`); it uses the same deadline as the ranking calls (`CATALOG_TIMEOUT_SECONDS`, default 2 s) and its failure ends the RPC with `INTERNAL`.
- Health ignores catalog availability.
- Metrics are RED, `build_info` and runtime metrics. There is no business counter (OBS-20 names orders, reservations and payments, none of which this service owns); how often the random fallback answers is visible only as `WARNING` logs (decision 2026-11-22).
- Health stays `SERVING` during the 2 s shutdown drain (it is static).
- `requirements.txt` was compiled for Python 3.13 (`--python-version 3.13`) while the image runs 3.12; it installs and runs there (verified by the image build and the local test run on Python 3.12), but the lock was not recompiled for 3.12.
