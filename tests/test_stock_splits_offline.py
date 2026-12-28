"""Verify the documented MNST split without rewriting filings or calling providers."""
import pytest

from smartmoney.analytics import consensus_moves
from smartmoney.api import _StoreConfluence, create_app
from smartmoney.api_signals import confluence_payload
from smartmoney.confluence_cache import cache_health, current_inputs
from smartmoney.db import Store
from smartmoney.diff import Move, diff_portfolios
from smartmoney.stock_splits import comparison_revision, split_between
from smartmoney.watch_metrics import calculate, quarters
from tests.confluence_fixtures import dated_cache
from tests.test_db_offline import AAPL, _save


MNST = "61174X109"
SCHRODER = "0001086619"
PREVIOUS, CURRENT = "2026-06-30", "2026-09-30"


def test_effective_date_and_quarter_scope():
    assert split_between(MNST, PREVIOUS, "2026-08-10") is None
    assert split_between(MNST, PREVIOUS, "2026-08-11").ratio == 2
    assert split_between(MNST, "2026-08-11", CURRENT) is None
    assert split_between(MNST, CURRENT, "2026-12-31") is None
    assert comparison_revision("2026-12-31") is None


def save(store, cik, period, shares, unit_value, *, option=""):
    ordinal = 1 if period == PREVIOUS else 2
    _save(store, cik, "Schroder" if cik == SCHRODER else f"Fund {cik}", "Test",
          f"{cik}-26-{ordinal:06d}", "13F-HR", f"2026-{8 if ordinal == 1 else 11:02d}-14", period,
          [("Monster Beverage Corp New", MNST, round(shares * unit_value), shares, option),
           ("Apple", AAPL, 1_000_000, 10_000, "")])


@pytest.mark.parametrize(("shares", "unit_value", "current", "expected"), [
    (9_905_932, 96.12, 15_781_533, Move.TRIM),
    (100, 96.12, 199, Move.HOLD),
    (100, 96.12, 200, Move.HOLD),
    (100, 96.12, 202, Move.ADD),
    (7_274, 48.06, 7_587, Move.ADD),
    (100, 72.5, 200, None),  # Neither reporting basis can be verified.
])
def test_compare_common_shares(shares, unit_value, current, expected, tmp_path):
    with Store(str(tmp_path / "market.db")) as store:
        save(store, SCHRODER, PREVIOUS, shares, unit_value)
        save(store, SCHRODER, CURRENT, current, 41.62)
        prev, curr = (store.load_portfolio(SCHRODER, day) for day in (PREVIOUS, CURRENT))
        changes = [r for r in diff_portfolios(prev, curr).changes if r.cusip == MNST]
        assert prev.positions[MNST, ""].shares == shares
        assert curr.positions[MNST, ""].shares == current
        if expected is None:
            assert not changes
        else:
            move, = changes
            assert move.move == expected
            assert move.prev_shares == shares and move.curr_shares == current
            assert move.prev_shares_comparable == (shares * 2 if unit_value == 96.12 else shares)
            assert move.share_change_pct == pytest.approx(current / move.prev_shares_comparable - 1)


def test_options_and_unknown_cusip_are_not_normalized(tmp_path):
    with Store(str(tmp_path / "market.db")) as store:
        save(store, SCHRODER, PREVIOUS, 10, 96.12, option="Call")
        save(store, SCHRODER, CURRENT, 20, 41.62, option="Call")
        prev, curr = (store.load_portfolio(SCHRODER, day) for day in (PREVIOUS, CURRENT))
        assert all(m.cusip != MNST for m in diff_portfolios(prev, curr).changes)
        for portfolio in (prev, curr):
            position = portfolio.positions[AAPL, ""]
            position.ticker = "MNST"  # Same ticker alone does not establish identity.
        curr.positions[AAPL, ""].shares *= 2
        move, = diff_portfolios(prev, curr).changes
        assert move.move == Move.ADD and move.share_change_pct == 1
        assert not move.adjustment()


def test_stock_fund_signals_and_cache_gate_use_the_same_correction(tmp_path, monkeypatch):
    path = tmp_path / "market.db"
    monkeypatch.setenv("SMARTMONEY_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("SMARTMONEY_CONFLUENCE_SCAN_MIN_FUNDS", "1")
    add, ambiguous = "0001067983", "0001489933"
    with Store(str(path)) as store:
        for cik, prev, value, curr in ((SCHRODER, 9_905_932, 96.12, 15_781_533),
                                      (add, 100, 96.12, 250),
                                      (ambiguous, 100, 72.5, 200)):
            save(store, cik, PREVIOUS, prev, value)
            save(store, cik, CURRENT, curr, 41.62)
        store.apply_resolution(MNST, "MNST", None, "test", 1)
        store.apply_resolution(AAPL, "AAPL", None, "test", 1)
        adds = consensus_moves(store, [SCHRODER, add, ambiguous], CURRENT, min_funds=1)
        assert [(row.ticker, row.n_funds) for row in adds] == [("MNST", 1)]
    http = create_app(str(path), open_mode=True).test_client()
    stock = http.get("/api/stocks/MNST").json
    rows = {r["cik"]: r for r in stock["movements"]}
    assert rows[SCHRODER]["move"] == "TRIM"
    assert rows[SCHRODER]["share_change_pct"] == pytest.approx(-.203430177)
    assert rows[SCHRODER]["prev_shares"] == 9_905_932
    assert rows[ambiguous]["move"] == "NONE"
    assert rows[ambiguous]["share_change_pct"] is None
    assert stock["score"]["components"]["buyers"] == 1
    assert stock["confidence"]["status"] == "review"
    assert b"20.34%" in http.get("/stocks/MNST").data
    fund = http.get(f"/api/fund/{SCHRODER}").json
    assert fund["moves"]["TRIM"][0]["pct"] == pytest.approx(-.203430177)
    assert fund["moves"]["TRIM"][0]["stock_split"]["ratio"] == 2
    watchlist = http.get("/api/watchlist/preview?tickers=MNST").json
    assert watchlist["items"][0]["movement_summary"]["buyers_count"] == 1
    discovery = http.get("/api/watchlist/discover?limit=10").json
    discovered = next(row for row in discovery["items"] if row["ticker"] == "MNST")
    assert discovered["movement_summary"]["buyers_count"] == 1
    assert discovered["action"] == "blocked"

    provider = _StoreConfluence(str(path), "fixture test@example.com")
    signals = provider._institutional(issuer_index={"MNST": "0000865752"})
    assert signals["MNST"].funds_accumulating == signals["MNST"].funds_trimming == 1
    scope = provider.confluence_metadata()["universe_coverage"]
    assert scope["movement_revision"] == comparison_revision(CURRENT)
    assert current_inputs(path) == (CURRENT, scope["input_sha256"])
    cache = dated_cache(path, {"signals": [{"ticker": "MNST"}]})
    assert cache_health(path, 90, payload=cache)["cache_status"] == "scope_changed"
    cache["metadata"]["universe_coverage"]["movement_revision"] = scope["movement_revision"]
    assert cache_health(path, 90, payload=cache)["edgar_refresh_verified"]

    def no_purchases(self, cik, *, window_days, strict):
        assert cik == "0000865752" and strict
        return []

    monkeypatch.setattr(provider, "_issuer_index", lambda: {"MNST": "0000865752"})
    monkeypatch.setattr("smartmoney.forms4.Form4Client.insider_filings", no_purchases)
    for window in (30, 90, 180):
        rows = provider.confluence(window)
        payload = confluence_payload(rows, window, metadata=provider.confluence_metadata())
        assert cache_health(path, window, payload=payload)["edgar_refresh_verified"]
        row, = payload["signals"]
        assert row["institutional"]["funds_accumulating"] == row["institutional"]["funds_trimming"] == 1
        assert row["institutional"]["net_funds"] == 0


def test_verified_policy_keeps_watch_exclusion_when_provider_ref_is_missing():
    periods = quarters(CURRENT)
    panel = {SCHRODER: {day: {"positions": {MNST: ["MNST", shares, value, .01, True]}}
                        for day, shares, value in ((PREVIOUS, 100, 9612), (CURRENT, 200, 8324))}}
    for reference in (None, {"MNST": {"splits": []}}):
        assert calculate(panel, periods, reference)[0] == {}
