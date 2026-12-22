"""Structured logs (OBS-30): one JSON object per line on stdout, the same field set as the Go services.

Fields: timestamp (RFC3339 UTC, fractional seconds), severity (debug, info, warning, error), message, service,
version, trace_id and span_id (hex, only while a valid span is active), error (string, on errors when known), stack
(the traceback as one string, when there is one), plus the keys of an optional extra={"fields": {...}}.
The ids are read from the current OpenTelemetry span when the line is formatted, so a line logged while a request
(gRPC server span) or a Kafka message (consumer span) is handled carries that trace. Only the OpenTelemetry API is
used here: with telemetry off the current span is never valid and the ids are simply absent.

Everything that goes through Python's logging comes out this way: the service logger, and through the root logger
the libraries (warnings and errors only), warnings.warn, uncaught and "unraisable" exceptions.
"""

import json
import logging
import re
import sys
import threading
import time
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime

from opentelemetry import trace

SERVICE_LOGGER = "recommendation-service"  # the code's logger, whatever OTEL_SERVICE_NAME says
MAX_STACK_CHARS = 8000  # one line has to stay below the 16 KiB at which container runtimes split it; the end is kept
DEFAULT_LEVEL = "info"
_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warn": logging.WARNING,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}
_SEVERITY = {
    logging.DEBUG: "debug",
    logging.INFO: "info",
    logging.WARNING: "warning",
    logging.ERROR: "error",
    logging.CRITICAL: "error",
}


def log_level(env: Mapping[str, str]) -> int:
    """LOG_LEVEL (debug, info, warning, error; case-insensitive), default info. An unknown value means info."""
    return _LEVELS.get(env.get("LOG_LEVEL", "").strip().lower(), logging.INFO)


def rfc3339(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _severity(levelno: int) -> str:
    return _SEVERITY.get(levelno) or ("error" if levelno > logging.ERROR else "debug")


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str, version: str):
        super().__init__()
        self.service, self.version = service, version

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": rfc3339(record.created),
            "severity": _severity(record.levelno),
            "message": record.getMessage(),
            "service": self.service,
            "version": self.version,
        }
        ctx = trace.get_current_span().get_span_context()
        if ctx.is_valid:  # all-zero ids (no span) are never written
            entry["trace_id"] = trace.format_trace_id(ctx.trace_id)
            entry["span_id"] = trace.format_span_id(ctx.span_id)
        entry.update(getattr(record, "fields", None) or {})  # logger.info("msg", extra={"fields": {...}})
        error, stack = getattr(record, "error", None), getattr(record, "stack", None)
        if record.exc_info and record.exc_info[0] is not None:
            kind, value, tb = record.exc_info
            if error is None and value is not None:
                error = f"{kind.__name__}: {value}"
            if tb is not None:
                stack = "".join(traceback.format_exception(kind, value, tb))
        elif record.stack_info:
            stack = record.stack_info
        if error:
            entry["error"] = str(error)
        if stack:
            entry["stack"] = str(stack)[-MAX_STACK_CHARS:]
        return json.dumps(entry, ensure_ascii=False, separators=(",", ":"))


class RepeatFilter(logging.Filter):
    """Let an identical message through at most once per `window` seconds. Durations do not make a message different.

    The OTLP exporters repeat "Transient error ... retrying in 0.86s" for as long as the collector is away."""

    _DURATION = re.compile(r"\d+(?:\.\d+)?\s*(?=(?:ms|s|secs?)\b)")

    def __init__(self, window: float = 60.0, clock=time.monotonic):
        super().__init__()
        self.window, self._clock, self._seen = window, clock, {}

    def filter(self, record: logging.LogRecord) -> bool:
        key, now = (record.name, self._DURATION.sub("N", record.getMessage())), self._clock()
        last = self._seen.get(key)
        if last is not None and now - last < self.window:
            return False
        if len(self._seen) > 1000:
            self._seen = {k: t for k, t in self._seen.items() if now - t < self.window}
        self._seen[key] = now
        return True


def make_handler(service: str, version: str, stream=None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter(service, version))
    return handler


def make_service_logger(handler: logging.Handler, level: int) -> logging.Logger:
    logger = logging.getLogger(SERVICE_LOGGER)
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return logger


def route_library_logs(handler: logging.Handler, level: int) -> None:
    """Everything that is not the service logger ends at the root logger: write it as JSON too, warnings and errors
    only (debug output of libraries can contain request bodies), repeats rate limited. Without a handler here Python
    prints such lines as plain text on stderr. The OTLP handler is deliberately not on the root logger: the exporters
    log their own failures."""
    handler.setLevel(max(level, logging.WARNING))
    handler.addFilter(RepeatFilter())
    logging.getLogger().addHandler(handler)
    logging.captureWarnings(True)  # warnings.warn would print two plain lines on stderr
    logging.raiseExceptions = False  # a failing handler would print a traceback on stderr


def log_startup_failure(logger: logging.Logger, exc: BaseException, what: str = "startup failed") -> None:
    logger.error(what, exc_info=(type(exc), exc, exc.__traceback__))


def install_excepthooks(logger: logging.Logger) -> None:
    """Uncaught exceptions in the main thread (also while importing), in other threads and in places that cannot
    raise (__del__, callbacks) become one JSON line with the traceback inside. The exit code stays 1 for the main
    thread."""

    def _main(exc_type, exc, tb):
        if issubclass(exc_type, KeyboardInterrupt):
            return
        logger.error("uncaught exception", exc_info=(exc_type, exc, tb))
        sys.stdout.flush()

    def _thread(args):
        logger.error(
            f"uncaught exception in thread {args.thread.name if args.thread else '?'}",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    def _unraisable(args):
        logger.error(
            "unraisable exception", exc_info=(args.exc_type, args.exc_value or args.exc_type(), args.exc_traceback)
        )

    sys.excepthook = _main
    threading.excepthook = _thread
    sys.unraisablehook = _unraisable
