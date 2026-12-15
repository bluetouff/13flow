"""
Research contract tests. No network.
"""

import io
import json
import tempfile
from pathlib import Path

from smartmoney import research
from smartmoney.research import (
    append_signal_history,
    confluence_v1_spec,
    read_signal_history,
    stable_json_hash,
)


def test_confluence_v1_spec_is_frozen_and_machine_readable():
    spec = confluence_v1_spec("abc123")
    assert spec["version"] == "confluence_v1"
    assert spec["status"] == "frozen_hypothesis_not_validated"
    assert spec["score_interpretation"]["is_probability"] is False
    assert spec["weight_version"] == "heuristic_default_v1"
    assert spec["parameters"]["combination_weights"]["institutional_breadth"] == 36.0
    assert spec["parameter_hash"] == stable_json_hash(spec["parameters"])


def test_signal_history_append_and_filter():
    payload = {
        "metadata": {"generated_at": "2026-07-02T16:00:00+00:00"},
        "signals": [
            {"ticker": "AAPL", "score": 81.2, "quadrant": "conviction"},
            {"ticker": "MSFT", "score": 62.5, "quadrant": "institutional_only"},
        ],
    }
    with tempfile.TemporaryDirectory() as d:
        path = str(Path(d) / "history.jsonl")
        report = append_signal_history([(90, "cache/confluence-90.json", payload)],
                                       path, code_commit="abc123")

        assert report["signals_appended"] == 2
        rows = read_signal_history(path, limit=10)
        assert [r["ticker"] for r in rows] == ["AAPL", "MSFT"]
        assert rows[0]["score_version"] == "confluence_v1"
        assert rows[0]["revision_hash"]
        assert read_signal_history(path, ticker="MSFT")[0]["score"] == 62.5
        assert read_signal_history(path, window_days=30) == []


def test_history_filters_before_limit_and_preserves_append_order(tmp_path):
    history = tmp_path / "history.jsonl"
    history.write_bytes(b"\n".join([
        b'{"ticker":"ABC","window_days":90,"score":1}',
        b'{"ticker":"ABC","window_days":90,"score":2}',
        b'{"ticker":"ABC","window_days":30,"score":3}',
        b'{"ticker":"XYZ","signal":{"ticker":"ABC"},"window_days":90,"score":4}',
        br'{"ticker":"\u0041BC","window_days":"90","score":5}',
        b'{"ticker":"ABC","window_days":"invalid"}',
        b'null', b'', b'not-json', b'{"ticker":"ABC","note":"\xff"}',
        b'{"ticker":"ABC","window_days":90,"score":',
    ]))
    rows = read_signal_history(history, limit=2, ticker="abc", window_days=90)
    assert [r["score"] for r in rows] == [2, 5]
    assert read_signal_history(history, ticker="MISSING") == []


def test_history_reassembles_utf8_and_freezes_the_read_boundary():
    original = "first\r\nÉclair\n雪\nlast".encode()
    for size in range(1, len(original) + 2):
        stream = io.BytesIO(original)
        lines = research._reverse_history_lines(stream, block_size=size)
        assert next(lines) == b"last"
        stream.seek(0, 2)
        stream.write(b"\nnew\n")
        assert [line.decode() for line in lines if line] == ["雪", "Éclair", "first"]


def test_history_limits_and_subsequent_appends(tmp_path):
    history = tmp_path / "history.jsonl"
    assert read_signal_history(history) == []
    history.touch()
    assert read_signal_history(history) == []
    history.write_bytes(b'{"ticker":"OLD"}\r\n' + b'{"ticker":"ABC"}\n' * 1000)
    rows = read_signal_history(history, limit=1001)
    assert len(rows) == 1000 and all(r["ticker"] == "ABC" for r in rows)
    with history.open("ab") as fh:
        fh.write(b'{"ticker":"NEW"}')
    assert [r["ticker"] for r in read_signal_history(history, limit=0)] == ["NEW"]


def test_history_limit_reads_only_the_requested_tail(tmp_path, monkeypatch):
    class MeteredFile(io.BytesIO):
        bytes_read = 0

        def read(self, size=-1):
            block = super().read(size)
            self.bytes_read += len(block)
            return block

        read1 = read

    path = tmp_path / "history.jsonl"
    history = MeteredFile(b'{"ticker":"OLD"}\n' * 100_000 + b'{"ticker":"LAST"}\n')

    def open_history(filename, mode, **kwargs):
        assert filename == path
        return history if mode == "rb" else io.TextIOWrapper(history, **kwargs)

    monkeypatch.setattr(research, "open", open_history, raising=False)
    rows = read_signal_history(path, limit=1)
    assert [r["ticker"] for r in rows] == ["LAST"]
    assert 0 < history.bytes_read <= 64 * 1024


def test_research_endpoints_are_read_only(monkeypatch):
    from smartmoney.api import create_app
    from smartmoney.db import Store

    with tempfile.TemporaryDirectory() as d:
        db = str(Path(d) / "market.db")
        Store(db).close()
        hist = Path(d) / "confluence-history.jsonl"
        hist.write_text(json.dumps({
            "ticker": "AAPL",
            "score": 81.2,
            "window_days": 90,
            "score_version": "confluence_v1",
            "source": str(hist),
            "private_note": "private-canary",
        }) + "\n", encoding="utf-8")
        monkeypatch.setenv("SMARTMONEY_CACHE_DIR", d)
        c = create_app(db, secure_cookies=False, open_mode=True).test_client()

        spec = c.get("/api/methodology/confluence-v1")
        assert spec.status_code == 200
        assert spec.get_json()["version"] == "confluence_v1"

        hist_resp = c.get("/api/signals/confluence/history?ticker=AAPL&window=90")
        assert hist_resp.status_code == 200
        body = hist_resp.get_json()
        assert body["metadata"]["append_only"] is True
        assert body["count"] == 1
        assert body["history"][0]["ticker"] == "AAPL"
        assert body["history"][0]["source"] == "13FLOW Confluence"
        rpc = c.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": "signals.history", "arguments": {}}})
        assert rpc.get_json()["result"]["structuredContent"]["history"] == body["history"]
        for response in (hist_resp, rpc):
            assert str(hist) not in response.get_data(as_text=True)
            assert "private-canary" not in response.get_data(as_text=True)
        assert json.loads(hist.read_text(encoding="utf-8"))["source"] == str(hist)
