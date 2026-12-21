"""Share public read models before forking. Never preload the Pro application."""
import os
import importlib
from pathlib import Path
import re
import sqlite3
import sys
import time


preload_app = (
    os.environ.get("SMARTMONEY_DB_READONLY") == "1"
    and os.environ.get("SMARTMONEY_PRO_API", "").strip().lower() not in {"1", "yes", "true", "on"}
    and os.environ.get("SMARTMONEY_DEMO", "0") == "0"
)


def on_starting(server):
    if not preload_app:
        return
    app = server.app.wsgi()
    warm = getattr(app, "extensions", {}).get("warm_public_market")
    if warm is not None:
        start = time.process_time()
        try:
            ready = warm()
        except (OSError, ValueError, sqlite3.Error):
            ready = False
        server.log.info("public_market_warm ready=%s cpu_ms=%.1f", ready,
                        (time.process_time() - start) * 1000)


def on_reload(server):
    # HUP keeps the listening socket but also retains the preloaded WSGI object.
    # Only an explicit release changes the application; existing workers retain
    # their own module dictionaries until their requests finish.
    marker = Path(__file__).with_name(".reload-revision")
    if not marker.exists():
        return
    revision = marker.read_text().strip()
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Invalid release revision")
    os.environ["SMARTMONEY_GIT_SHA"] = revision
    importlib.invalidate_caches()
    for name in tuple(sys.modules):
        if name in ("wsgi", "smartmoney") or name.startswith("smartmoney."):
            del sys.modules[name]
    server.app.callable = None
    on_starting(server)
