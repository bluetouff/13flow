"""Share public read models before forking. Never preload the Pro application."""
import os
import sqlite3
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
