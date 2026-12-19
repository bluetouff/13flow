from flask import Flask

from smartmoney.request_cost import install


def test_cpu_report_aggregates_only_configured_route_templates(caplog):
    app = Flask(__name__)
    wall = cpu = 0
    install(app, interval_seconds=1, wall_clock=lambda: wall, cpu_clock=lambda: cpu)

    @app.get("/funds/<cik>")
    def detail(cik):
        nonlocal cpu, wall
        cpu += 100_000_000
        wall += 600_000_000
        return "ok"

    client = app.test_client()
    assert client.get("/funds/123456789?private=do-not-log").status_code == 200
    assert not caplog.records
    assert client.get("/funds/987654321?hidden=also-private").status_code == 200
    report, = caplog.messages
    assert "requests=2 cpu_ms=200.0" in report
    assert "/funds/<cik>:2/200.0/100.0" in report
    assert all(value not in report for value in ("123456789", "987654321", "private", "hidden"))
