# 2. Logs are read from stdout; the OTLP log push can be switched off

Status: accepted (2026-12-04; platform decisions OB-7 and I-23).

## Context

In the cluster a node collector reads the containers' stdout and stderr. The service also pushed every record over OTLP, so each line would be stored twice. Some output was not JSON: with the collector unreachable the OTLP exporters printed their retry messages through Python's last-resort handler as plain text on stderr, gRPC's C core wrote its own lines, and an uncaught exception was one JSON line without its traceback.

## Decision

- `OTEL_LOGS_EXPORTER=none` stops the OTLP push of the logs. Traces, metrics and profiles are not affected; unset (or `otlp`) pushes as before. Any other value is named in the `telemetry` field of the `starting` line and the logs are pushed.
- Library output goes through the service's JSON format: a handler on the root logger for warnings and above, with a filter that lets the same text through once per minute (the exporters repeat "retrying in 0.86s" for as long as the collector is away; the durations do not count as a difference). The OTLP handler stays on the service logger and off the root, so the exporters' own failures cannot loop back into the push.
- `warnings.warn`, uncaught exceptions (main thread and threads) and unraisable exceptions are JSON lines. A traceback is the string `stack` inside the object (the last 8000 characters), the summary stays in `error`.
- The image sets `GRPC_VERBOSITY=NONE` for the C core's text lines.

## Consequences

- A crash inside the gRPC C core (SIGSEGV, SIGABRT) is not a Python exception and writes nothing as JSON; the node collector and the restart count show it.
- With the C core silenced, the hint in gRPC's own error text ("set GRPC_VERBOSITY=debug") has to be followed by setting that variable on the container, which brings the plain lines back for the debugging session.
- With the push off, the logs can only be read through the container runtime (`docker logs`, `kubectl logs`) or the node collector.
