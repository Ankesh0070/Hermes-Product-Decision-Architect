"""In-process operational metrics, exposed at GET /metrics (Prometheus text) and GET /metrics?format=json.

No external infrastructure and no dependency: counters, gauges and fixed-bucket histograms behind one lock.
Everything is PER PROCESS (the API is designed to run as one process; see docs/OPERATIONS.md), and resets on restart,
which is the normal counter contract: a scraper computes rates, so a reset is just a dip.

Cardinality is the way a metrics system hurts you, so it is bounded on purpose:
  * the declared label NAMES are fixed per metric, and `inc` refuses anything else;
  * `route` is the route TEMPLATE (about 45 values) or one of three fixed placeholders, never the raw URL;
  * method collapses to a fixed set; status is an HTTP code; error_code comes from the closed ErrorCode enum;
  * a hard cap on series per metric drops (and counts) anything beyond it instead of growing without bound.
Nothing in a label is a person, a key, a product id or any user-supplied text.
"""
import threading
import time
from dataclasses import dataclass
from typing import Optional

PROMETHEUS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
KNOWN_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
MAX_SERIES_PER_METRIC = 1000
MAX_LABEL_LENGTH = 80


@dataclass(frozen=True)
class MetricSpec:
    name: str
    kind: str                       # counter | gauge | histogram
    help: str
    labels: tuple = ()


CATALOG = {s.name: s for s in (
    MetricSpec("hermes_http_requests_total", "counter",
               "HTTP requests answered, by method, route template and status code.", ("method", "route", "status")),
    MetricSpec("hermes_http_request_duration_seconds", "histogram",
               "Time from first byte received to response fully sent, by method and route template.",
               ("method", "route")),
    MetricSpec("hermes_http_errors_total", "counter",
               "Error responses (status >= 400), by stable API error code and status.", ("error_code", "status")),
    MetricSpec("hermes_http_requests_in_flight", "gauge", "Requests being served right now."),
    MetricSpec("hermes_decisions_total", "counter",
               "Approval workflow outcomes: approved, rejected, or refused by a business rule.", ("kind", "outcome")),
    MetricSpec("hermes_evidence_validation_total", "counter",
               "Evidence validated, by where it was submitted and its validation status.", ("source", "status")),
    MetricSpec("hermes_rate_limit_events_total", "counter",
               "Requests refused by a rate limit (every one, not just the ones that reach the security-event table).",
               ("scope",)),
    MetricSpec("hermes_security_events_total", "counter",
               "Denied, invalid or failed requests by security-event type (AUTH_FAILED, ACCESS_DENIED, ...).",
               ("event_type",)),
    MetricSpec("hermes_idempotent_replays_total", "counter",
               "Requests answered from the idempotency store instead of being executed again."),
    MetricSpec("hermes_process_uptime_seconds", "gauge", "Seconds since this process started."),
    MetricSpec("hermes_build_info", "gauge", "Always 1; the labels carry the version and schema version.",
               ("version", "schema_version")),
    MetricSpec("hermes_metrics_dropped_series_total", "counter",
               "Label combinations refused because a metric hit its series cap (should always be 0)."),
)}


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _clean(value) -> str:
    return str(value)[:MAX_LABEL_LENGTH]


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


class Metrics:
    def __init__(self, clock=time.time):
        self._lock = threading.Lock()
        self._clock = clock
        self._started = clock()
        self._counters: dict = {n: {} for n, s in CATALOG.items() if s.kind == "counter"}
        self._gauges: dict = {n: {} for n, s in CATALOG.items() if s.kind == "gauge"}
        self._hist: dict = {n: {} for n, s in CATALOG.items() if s.kind == "histogram"}

    # ---- writing ----
    def _key(self, spec: MetricSpec, labels: Optional[dict]) -> tuple:
        labels = labels or {}
        if set(labels) != set(spec.labels):
            raise KeyError(f"{spec.name} takes labels {spec.labels}, got {tuple(labels)}")
        return tuple(_clean(labels[name]) for name in spec.labels)

    def _slot(self, store: dict, spec: MetricSpec, key: tuple, factory):
        series = store[spec.name]
        if key not in series:
            if len(series) >= MAX_SERIES_PER_METRIC:
                self._counters["hermes_metrics_dropped_series_total"][()] = \
                    self._counters["hermes_metrics_dropped_series_total"].get((), 0) + 1
                return None
            series[key] = factory()
        return series[key]

    def inc(self, name: str, labels: Optional[dict] = None, value: float = 1) -> None:
        spec = CATALOG[name]
        if spec.kind != "counter":
            raise TypeError(f"{name} is a {spec.kind}, not a counter")
        key = self._key(spec, labels)
        with self._lock:
            if self._slot(self._counters, spec, key, lambda: 0) is None:
                return
            self._counters[name][key] += value

    def set_gauge(self, name: str, value: float, labels: Optional[dict] = None) -> None:
        spec = CATALOG[name]
        if spec.kind != "gauge":
            raise TypeError(f"{name} is a {spec.kind}, not a gauge")
        key = self._key(spec, labels)
        with self._lock:
            if self._slot(self._gauges, spec, key, lambda: 0) is None:
                return
            self._gauges[name][key] = value

    def observe(self, name: str, value: float, labels: Optional[dict] = None) -> None:
        spec = CATALOG[name]
        if spec.kind != "histogram":
            raise TypeError(f"{name} is a {spec.kind}, not a histogram")
        key = self._key(spec, labels)
        with self._lock:
            slot = self._slot(self._hist, spec, key, lambda: {"buckets": [0] * len(DURATION_BUCKETS), "sum": 0.0, "count": 0})
            if slot is None:
                return
            for i, bound in enumerate(DURATION_BUCKETS):
                if value <= bound:
                    slot["buckets"][i] += 1
            slot["sum"] += value
            slot["count"] += 1

    # ---- reading ----
    def counter_value(self, name: str, labels: Optional[dict] = None) -> float:
        """Convenience for tests and health logic: the current value (0 if never incremented)."""
        spec = CATALOG[name]
        with self._lock:
            return self._counters[name].get(self._key(spec, labels), 0)

    def counter_total(self, name: str) -> float:
        with self._lock:
            return sum(self._counters[name].values())

    def set_runtime(self, *, in_flight: int, version: str, schema_version: int) -> None:
        """Gauges whose value is read at scrape time rather than maintained."""
        self.set_gauge("hermes_http_requests_in_flight", in_flight)
        self.set_gauge("hermes_process_uptime_seconds", round(self._clock() - self._started, 3))
        self.set_gauge("hermes_build_info", 1, {"version": version, "schema_version": schema_version})

    def snapshot(self) -> dict:
        with self._lock:
            def series(store, name):
                spec = CATALOG[name]
                return [{"labels": dict(zip(spec.labels, key)), "value": value} for key, value in sorted(store[name].items())]
            out = {"counters": {}, "gauges": {}, "histograms": {}}
            for name in self._counters:
                out["counters"][name] = series(self._counters, name)
            for name in self._gauges:
                out["gauges"][name] = series(self._gauges, name)
            for name, by_key in self._hist.items():
                spec = CATALOG[name]
                out["histograms"][name] = [
                    {"labels": dict(zip(spec.labels, key)), "buckets": dict(zip(map(str, DURATION_BUCKETS), h["buckets"])),
                     "sum": round(h["sum"], 6), "count": h["count"]} for key, h in sorted(by_key.items())]
            return out

    def render_prometheus(self) -> str:
        lines = []
        with self._lock:
            for name, spec in CATALOG.items():
                lines.append(f"# HELP {name} {spec.help}")
                lines.append(f"# TYPE {name} {spec.kind}")

                def labelled(key, extra=()):
                    pairs = list(zip(spec.labels, key)) + list(extra)
                    return "{" + ",".join(f'{k}="{_escape(str(v))}"' for k, v in pairs) + "}" if pairs else ""

                if spec.kind == "histogram":
                    for key, h in sorted(self._hist[name].items()):
                        for bound, count in zip(DURATION_BUCKETS, h["buckets"]):
                            lines.append(f"{name}_bucket{labelled(key, (('le', _fmt(bound)),))} {count}")
                        lines.append(f"{name}_bucket{labelled(key, (('le', '+Inf'),))} {h['count']}")
                        lines.append(f"{name}_sum{labelled(key)} {_fmt(round(h['sum'], 6))}")
                        lines.append(f"{name}_count{labelled(key)} {h['count']}")
                else:
                    store = self._counters if spec.kind == "counter" else self._gauges
                    values = store[name]
                    if not values and not spec.labels:
                        lines.append(f"{name} 0")                  # an unlabelled metric always has a value
                    for key, value in sorted(values.items()):
                        lines.append(f"{name}{labelled(key)} {_fmt(value)}")
        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------------------------------------------
# What counts as an approval workflow outcome. Keyed by (method, route template) and kept next to the policy table by
# a test: every route that needs the decision:approve permission must appear here, so a new approve/reject endpoint
# cannot silently go uncounted.
DECISION_ROUTES = {
    ("POST", "/drafts/{draft_id}/approve"): ("draft", "approved"),
    ("POST", "/drafts/{draft_id}/reject"): ("draft", "rejected"),
    ("POST", "/reviews/{review_id}/approve"): ("review", "approved"),
    ("POST", "/reviews/{review_id}/reject"): ("review", "rejected"),
    ("POST", "/proposals/{proposal_id}/approve"): ("proposal", "approved"),
    ("POST", "/proposals/{proposal_id}/reject"): ("proposal", "rejected"),
}

# A 4xx from an approve/reject route is a *refusal* when a business rule said no (as opposed to bad credentials or a
# malformed body, which are not decisions the workflow made).
REFUSAL_CODES = frozenset({"ALREADY_DECIDED", "STALE_VERSION", "EVIDENCE_BLOCKED", "WARNINGS_NOT_ACKNOWLEDGED",
                           "INVALID_APPROVAL", "PROPOSAL_REJECTED", "CONFLICT", "INVALID_INPUT"})


def method_label(method: str) -> str:
    return method if method in KNOWN_METHODS else "OTHER"


def rate_limit_scope(event_detail: dict) -> str:
    """Which limit refused the request: failed logins per IP, repeated probing, or the per-key read / write bucket."""
    if event_detail.get("scope") in ("auth_failures", "probing"):
        return event_detail["scope"]
    return event_detail.get("bucket") if event_detail.get("bucket") in ("read", "write") else "other"
