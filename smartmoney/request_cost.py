"""Private process-local journal counters; route templates are the only labels."""
from threading import Lock
from time import monotonic_ns, thread_time_ns

from flask import g, request


def install(app, *, interval_seconds=30, wall_clock=monotonic_ns, cpu_clock=thread_time_ns):
    bins = {}
    lock = Lock()
    start = wall_clock()
    interval = interval_seconds * 1_000_000_000

    @app.before_request
    def begin():
        g.request_cost_started = cpu_clock()

    @app.teardown_request
    def record(_error):
        nonlocal start
        began = g.pop("request_cost_started", None)
        if began is None:
            return
        # A rule template is configured by the application, never supplied by a client.
        route = request.url_rule.rule if request.url_rule else "unmatched"
        used = max(0, cpu_clock() - began)
        ready = None
        with lock:
            now = wall_clock()
            counts = bins.setdefault(route, [0, 0, 0])
            counts[0] += 1
            counts[1] += used
            counts[2] = max(counts[2], used)
            if now - start >= interval:
                ready = sorted(bins.items(), key=lambda entry: (-entry[1][1], entry[0]))
                seconds = (now - start) / 1e9
                bins.clear()
                start = now
        if ready:
            detail = " ".join(
                f"{label}:{n}/{total / 1e6:.1f}/{peak / 1e6:.1f}"
                for label, (n, total, peak) in ready[:8]
            )
            total = sum(v[1] for _, v in ready)
            count = sum(v[0] for _, v in ready)
            app.logger.warning("request_cpu window_s=%.1f requests=%d cpu_ms=%.1f top=%s",
                               seconds, count, total / 1e6, detail)
