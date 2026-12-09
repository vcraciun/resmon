"""Tests the pipeline runs before it builds an image.

These are fast and have no dependencies on purpose: they run in the CI job
directly, with no database and no container. Anything that needs Postgres
belongs in the integration check that runs against the built image (step 2.4).
"""

import app as resmon


def test_metrics_shape():
    m = resmon.read_metrics()
    for key in ("hostname", "cpu", "memory", "disk", "processes"):
        assert key in m, f"missing {key}"
    assert m["processes"] > 0
    assert m["cpu"]["cores"] > 0


def test_percentages_are_percentages():
    m = resmon.read_metrics()
    for section in ("cpu", "memory", "disk"):
        pct = m[section]["percent"]
        assert 0.0 <= pct <= 100.0, f"{section} reported {pct}%"


def test_memory_totals_are_consistent():
    m = resmon.read_metrics()
    assert m["memory"]["used_mb"] <= m["memory"]["total_mb"]
    assert m["disk"]["used_gb"] <= m["disk"]["total_gb"]


def test_health_endpoint_reports_ok():
    with resmon.app.test_client() as c:
        r = c.get("/healthz")
        assert r.status_code == 200
        body = r.get_json()
        assert body["status"] == "ok"
        assert "version" in body


def test_service_works_without_a_database():
    """The point of the optional dependency, asserted rather than assumed."""
    assert resmon.DATABASE_URL in (None, ""), \
        "run the unit tests without DATABASE_URL set"
    assert resmon.db_connect() is None
    assert resmon.db_record(resmon.read_metrics()) is False
    assert resmon.db_history() == []

    with resmon.app.test_client() as c:
        assert c.get("/").status_code == 200
        assert c.get("/api/metrics").status_code == 200
        assert c.get("/api/history").get_json() == {"readings": []}


def test_health_reports_a_known_database_state():
    """Regression guard.

    An earlier version computed the database state once, at import, and stored
    it in app.config. That produced two failure modes: 'unknown' when the key
    was missing, and a permanent 'error' when the app started before Postgres.
    The state is now evaluated per request, so the only valid answers are these
    three.
    """
    with resmon.app.test_client() as c:
        state = c.get("/healthz").get_json()["database"]
    assert state in ("connected", "disabled", "error"), state
    assert state == "disabled", "no DATABASE_URL, so it must say disabled"


def test_metrics_endpoint_is_json():
    with resmon.app.test_client() as c:
        r = c.get("/api/metrics")
        assert r.status_code == 200
        assert r.is_json
        assert r.get_json()["cpu"]["percent"] >= 0
