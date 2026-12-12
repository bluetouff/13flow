"""Synthetic, explicitly dated cache receipts for offline HTTP rendering tests."""
from datetime import datetime, timezone

from smartmoney.confluence_cache import current_inputs


def dated_cache(path, payload, window=90):
    quarter, digest = current_inputs(path)
    n = len(payload["signals"])
    now = datetime.now(timezone.utc).isoformat()
    payload.setdefault("kpis", {}).update(n_signals=n, window_days=window)
    payload.update(generated_at=now, metadata={
        "provider": "live_store_confluence", "edgar_refresh_verified": True,
        "edgar_refresh": {"oldest_source_checked_at": now, "completed_at": now,
                          "issuers_checked": n, "issuers_requested": n, "issuer_failures": 0},
        "universe_coverage": {"report_date": quarter, "input_sha256": digest, "eligible_tickers": n},
    })
    return payload
