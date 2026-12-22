"""Everything on stdout is one JSON object per line, nothing on stderr, and OTEL_LOGS_EXPORTER=none stops only the
log push. The process tests run the real modules in a subprocess."""

import json
import logging
import signal
import subprocess
import sys
import threading
import time
from concurrent import futures

import pytest

import logsetup
from tests.test_lifecycle import _clean_env, _free_port, app_dir  # noqa: F401  (app_dir is a fixture)


def test_repeats_that_differ_only_in_a_duration_are_one_message():
    flt = logsetup.RepeatFilter(clock=lambda: 0.0)

    def record(text):
        return logging.LogRecord("opentelemetry.exporter", logging.WARNING, "f.py", 1, text, None, None)

    assert flt.filter(record("exporting metrics to alloy:4317, retrying in 0.86s."))
    assert not flt.filter(record("exporting metrics to alloy:4317, retrying in 1.93s."))
    assert flt.filter(record("exporting traces to alloy:4317, retrying in 1.93s."))


def test_a_repeat_is_let_through_again_after_the_window():
    now = [0.0]
    flt = logsetup.RepeatFilter(window=60, clock=lambda: now[0])
    record = logging.LogRecord("lib", logging.WARNING, "f.py", 1, "same text", None, None)
    assert flt.filter(record) and not flt.filter(record)
    now[0] = 61
    assert flt.filter(record)


_NOISY = """
import logging, sys, threading, warnings
sys.path.insert(0, "src")
import server
exporter = logging.getLogger("opentelemetry.exporter.otlp.proto.grpc.exporter")
exporter.warning("Transient error encountered while exporting metrics to alloy:4317, retrying in 0.86s.")
exporter.warning("Transient error encountered while exporting metrics to alloy:4317, retrying in 1.99s.")
logging.getLogger("some.library").info("library chatter")
logging.getLogger("some.library").debug("body of a request")
logging.getLogger("some.library").error("two\\nlines")
warnings.warn("old api")

def boom():
    raise RuntimeError("boom")

thread = threading.Thread(target=boom, name="worker")
thread.start()
thread.join()

class Broken:
    def __del__(self):
        raise KeyError("in __del__")

Broken()
raise SystemError("last words")
"""


def test_library_lines_warnings_and_uncaught_exceptions_are_json_on_stdout(app_dir):  # noqa: F811
    proc = subprocess.run(
        [sys.executable, "-c", _NOISY],
        cwd=app_dir,
        env=_clean_env(PYTHONUNBUFFERED="1", LOG_LEVEL="debug", PRODUCT_CATALOG_SERVICE_ADDR="127.0.0.1:1"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 1 and proc.stderr == ""
    lines = [json.loads(line) for line in proc.stdout.splitlines()]
    messages = [entry["message"] for entry in lines]
    assert sum("Transient error" in m for m in messages) == 1  # the repeat is held back
    assert not any("chatter" in m or "body of" in m for m in messages)  # warnings and errors of libraries only
    assert "two\nlines" in messages
    assert any("old api" in m for m in messages)
    thread = next(e for e in lines if e["message"] == "uncaught exception in thread worker")
    assert thread["error"] == "RuntimeError: boom" and "in boom" in thread["stack"]
    assert any(e["message"] == "unraisable exception" and "in __del__" in e["stack"] for e in lines)
    assert lines[-1]["message"] == "uncaught exception" and "SystemError: last words" in lines[-1]["stack"]
    assert all(e["service"] == "recommendation-service" and e["severity"] in ("warning", "error") for e in lines)


def test_a_taken_port_is_reported_in_json_only(app_dir):  # noqa: F811
    import socket

    with socket.socket(socket.AF_INET6) as taken:
        taken.bind(("::", 0))
        taken.listen()
        proc = subprocess.run(
            [sys.executable, "src/server.py"],
            cwd=app_dir,
            env=_clean_env(
                PORT=str(taken.getsockname()[1]),
                PYTHONUNBUFFERED="1",
                PRODUCT_CATALOG_SERVICE_ADDR="127.0.0.1:1",
                GRPC_VERBOSITY="NONE",  # what the image sets: gRPC's C core writes its own text lines otherwise
            ),
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert proc.returncode != 0 and proc.stderr == ""
    lines = [json.loads(line) for line in proc.stdout.splitlines()]
    assert lines[-1]["severity"] == "error" and "bind" in lines[-1]["error"].lower()
    assert lines[-1]["stack"].startswith("Traceback")


# -- what is pushed over OTLP ----------------------------------------------------


class Collector:
    """A stand-in OTLP/gRPC receiver that counts the export requests per signal."""

    def __init__(self):
        import grpc
        from opentelemetry.proto.collector.logs.v1 import logs_service_pb2 as logs_pb2
        from opentelemetry.proto.collector.logs.v1 import logs_service_pb2_grpc as logs_grpc
        from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2 as metrics_pb2
        from opentelemetry.proto.collector.metrics.v1 import metrics_service_pb2_grpc as metrics_grpc
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2 as trace_pb2
        from opentelemetry.proto.collector.trace.v1 import trace_service_pb2_grpc as trace_grpc

        self.requests = {"traces": [], "metrics": [], "logs": []}
        collector = self

        def service(base, signal_name, response):
            def export(_self, request, _context):
                collector.requests[signal_name].append(request)
                return response()

            return type("Receiver", (base,), {"Export": export})()

        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=4))
        trace_grpc.add_TraceServiceServicer_to_server(
            service(trace_grpc.TraceServiceServicer, "traces", trace_pb2.ExportTraceServiceResponse), self.server
        )
        metrics_grpc.add_MetricsServiceServicer_to_server(
            service(metrics_grpc.MetricsServiceServicer, "metrics", metrics_pb2.ExportMetricsServiceResponse),
            self.server,
        )
        logs_grpc.add_LogsServiceServicer_to_server(
            service(logs_grpc.LogsServiceServicer, "logs", logs_pb2.ExportLogsServiceResponse), self.server
        )
        self.port = self.server.add_insecure_port("127.0.0.1:0")
        self.server.start()

    def close(self):
        self.server.stop(None)


def run_until_ready_then_stop(app_dir, ready, **env):  # noqa: F811
    """Start the real server, call its health check, wait for `ready()`, SIGTERM it; returns (code, stdout, stderr)."""
    import grpc

    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "src/server.py"],
        cwd=app_dir,
        env=_clean_env(PORT=str(port), PYTHONUNBUFFERED="1", PRODUCT_CATALOG_SERVICE_ADDR="127.0.0.1:1", **env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            grpc.channel_ready_future(channel).result(timeout=60)
            # the health check by its method name: test_server.py replaces the generated health stubs in sys.modules
            check = channel.unary_unary(
                "/grpc.health.v1.Health/Check", request_serializer=lambda _: b"", response_deserializer=lambda b: b
            )
            assert check(None, timeout=10)  # a SERVING response is not empty
        deadline, pause = time.monotonic() + 60, threading.Event()
        while not ready():
            assert time.monotonic() < deadline, "timed out"
            pause.wait(0.05)
        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    return proc.returncode, stdout, stderr


@pytest.mark.parametrize("switch, pushed", [(None, True), ("otlp", True), ("none", False), (" None ", False)])
def test_the_log_switch_stops_only_the_log_push(app_dir, switch, pushed):  # noqa: F811
    collector = Collector()
    env = {"OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector.port}", "OTEL_METRIC_EXPORT_INTERVAL": "200"}
    if switch is not None:
        env["OTEL_LOGS_EXPORTER"] = switch
    try:
        code, stdout, stderr = run_until_ready_then_stop(app_dir, lambda: collector.requests["metrics"], **env)
    finally:
        collector.close()
    assert code == 0 and stderr == ""
    assert collector.requests["traces"] and collector.requests["metrics"]
    assert bool(collector.requests["logs"]) is pushed
    starting = next(e for e in map(json.loads, stdout.splitlines()) if e["message"] == "starting")
    assert ("logs on stdout only" in starting["telemetry"]) is (not pushed)
    if pushed:
        bodies = [
            record.body.string_value
            for request in collector.requests["logs"]
            for resource in request.resource_logs
            for scope in resource.scope_logs
            for record in scope.log_records
        ]
        assert "starting" in bodies


def test_an_unsupported_value_is_reported_and_pushes(app_dir):  # noqa: F811
    collector = Collector()
    env = {
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector.port}",
        "OTEL_METRIC_EXPORT_INTERVAL": "200",
        "OTEL_LOGS_EXPORTER": "console",
    }
    try:
        code, stdout, stderr = run_until_ready_then_stop(app_dir, lambda: collector.requests["metrics"], **env)
    finally:
        collector.close()
    assert code == 0 and stderr == ""
    assert collector.requests["logs"]
    starting = next(e for e in map(json.loads, stdout.splitlines()) if e["message"] == "starting")
    assert "OTEL_LOGS_EXPORTER=console is not supported" in starting["telemetry"]


def test_a_collector_that_refuses_connections_leaves_only_json_on_stdout(app_dir):  # noqa: F811
    nobody = f"http://127.0.0.1:{_free_port()}"
    started = time.monotonic()
    code, stdout, stderr = run_until_ready_then_stop(
        app_dir,
        lambda: time.monotonic() - started > 8,  # long enough for several export attempts and profile uploads
        OTEL_EXPORTER_OTLP_ENDPOINT=nobody,
        OTEL_METRIC_EXPORT_INTERVAL="500",
        PYROSCOPE_ADDR=nobody,
    )
    assert code == 0 and stderr == "", stderr
    lines = [json.loads(line) for line in stdout.splitlines()]
    assert any("export" in e["message"].lower() for e in lines)  # the failures are visible
    assert len(lines) < 40
