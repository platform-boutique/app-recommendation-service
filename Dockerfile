# ---- Build stage ----
FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89 AS builder

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

RUN apk add --no-cache g++ linux-headers

WORKDIR /build

# Install dependencies from the fully pinned lock (includes grpcio-tools for proto compilation;
# requirements.in is its source; regenerate with uv pip compile)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Generate proto stubs
COPY proto/ ./proto/
RUN mkdir -p generated \
    && python -m grpc_tools.protoc \
        -I proto \
        --python_out=generated \
        --grpc_python_out=generated \
        proto/recommendation.proto \
    && touch generated/__init__.py \
    && sed -i 's/^import recommendation_pb2 as recommendation__pb2/from . import recommendation_pb2 as recommendation__pb2/' generated/recommendation_pb2_grpc.py

# ---- Runtime stage ----
FROM python:3.12-alpine@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89 AS runtime

ARG SERVICE_VERSION=dev
ARG SERVICE_COMMIT=unknown

LABEL org.opencontainers.image.title="recommendation-service" \
      org.opencontainers.image.source="https://github.com/platform-boutique/app-recommendation-service" \
      org.opencontainers.image.revision="${SERVICE_COMMIT}" \
      org.opencontainers.image.version="${SERVICE_VERSION}" \
      org.opencontainers.image.licenses="Apache-2.0"

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV SERVICE_VERSION=${SERVICE_VERSION} \
    SERVICE_COMMIT=${SERVICE_COMMIT}

# gRPC's C core writes its own plain text lines to stderr (for example "E1204 ... add_port.cc:83] Failed to add port to
# server"); the same failures reach the log as Python exceptions in JSON. Must be set before grpc is imported.
ENV GRPC_VERBOSITY=NONE

# apk upgrade: the base image (python:3.12-alpine, Alpine 3.24.4) ships krb5-libs 1.22.2-r1 with 16 HIGH CVEs fixed in 1.22.3-r0;
# the Trivy gate fails on fixed HIGH findings, so the runtime stage takes the current Alpine packages.
# The CI build cache (registry) reuses this layer while the instruction text is unchanged, and then keeps old packages: change
# PACKAGES_AS_OF (a date) whenever the scan reports fixable findings that a clean local build does not show (2026-12-22).
ARG PACKAGES_AS_OF=2026-12-22
RUN echo "Alpine packages as of ${PACKAGES_AS_OF}" \
    && apk upgrade --no-cache \
    && apk add --no-cache libstdc++ \
    && addgroup -S -g 10001 appgroup && adduser -S -u 10001 -G appgroup appuser

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy generated proto stubs
COPY --from=builder --chown=appuser:appgroup /build/generated ./src/generated/

# Copy application source
COPY --chown=appuser:appgroup src/ ./src/

# Numeric so Kubernetes runAsNonRoot can verify it (IMG-02: UID:GID 10001)
USER 10001:10001

EXPOSE 8080

# Exec form (CODE-03): python runs the probe directly, no shell. PORT is read inside Python.
HEALTHCHECK --interval=10s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, grpc; ch=grpc.insecure_channel('localhost:' + (os.environ.get('PORT') or '8080')); grpc.channel_ready_future(ch).result(timeout=3)"]

ENTRYPOINT ["python", "src/server.py"]