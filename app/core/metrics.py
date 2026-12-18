"""Prometheus metrics, exposed at GET /metrics."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS = Counter("binaya_http_requests_total", "HTTP requests", ["method", "route", "status"])
HTTP_LATENCY = Histogram(
    "binaya_http_request_duration_seconds",
    "HTTP request latency",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
JOBS_PROCESSED = Counter("binaya_jobs_processed_total", "Background jobs processed", ["kind", "outcome"])
WS_CONNECTIONS = Gauge("binaya_ws_connections", "Open WebSocket connections on this instance")
REALTIME_EVENTS = Counter("binaya_realtime_events_total", "Realtime events delivered", ["type"])
TRIAGE_RESULTS = Counter("binaya_triage_total", "Ticket triage results", ["source"])
GATE_CHECKINS = Counter("binaya_gate_checkins_total", "Gate check-in attempts", ["result", "offline"])
