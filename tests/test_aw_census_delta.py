# tests/test_aw_census_delta.py — D-4252 paid census delta.
#
# The card's contract, exercised here:
#   • the paid census returns added[] / died[] / dead[] / last_seen{} beside the
#     same five totals, all computed against a stored prior snapshot;
#   • the free route is untouched — same five keys, no delta, no history;
#   • no cursor parameter exists (the service keeps the snapshots);
#   • an upstream feed failure is a 502 that RELEASES the payment, so a retry
#     with the same payment is served instead of a cached error.
import importlib
import json
import shutil
import socket
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pytest

import aw_census_delta as delta


# ── module: the diff itself ──────────────────────────────────────────────────

def test_first_snapshot_calls_every_endpoint_new(tmp_path):
    path = tmp_path / "snap.json"
    out = delta.record(path,
                       urls=["https://a/mcp", "https://b/mcp"],
                       dead_pairs=[["https://b/mcp", "B"]],
                       dead_total=1,
                       now="2026-11-10T18:00:00Z")
    assert out["first_snapshot"] is True
    assert out["prior_snapshot_at"] is None
    assert [a["url"] for a in out["added"]] == ["https://a/mcp", "https://b/mcp"]
    assert out["died"] == []
    assert out["last_seen"]["https://b/mcp"] == {"at": "2026-11-10T18:00:00Z",
                                                 "state": "dead"}
    assert out["last_seen"]["https://a/mcp"]["state"] == "not_dead"
    assert out["counts"] == {"endpoints": 2, "added": 2, "died": 0,
                             "dead_listed": 1}
    assert out["dead"] == [{"url": "https://b/mcp", "name": "B"}]


def test_second_snapshot_reports_additions_deaths_and_departures(tmp_path):
    path = tmp_path / "snap.json"
    delta.record(path, urls=["https://keep/mcp", "https://dies/mcp",
                             "https://leaves/mcp"],
                 dead_pairs=[], dead_total=0, now="2026-11-10T18:00:00Z")
    out = delta.record(path,
                       urls=["https://keep/mcp", "https://dies/mcp",
                             "https://new/mcp"],
                       dead_pairs=[["https://dies/mcp", "Dies"]],
                       dead_total=1, now="2026-11-10T19:00:00Z")
    assert out["first_snapshot"] is False
    assert out["prior_snapshot_at"] == "2026-11-10T18:00:00Z"
    assert [a["url"] for a in out["added"]] == ["https://new/mcp"]
    assert out["added"][0]["first_seen"] == "2026-11-10T19:00:00Z"
    assert out["died"] == [
        {"url": "https://dies/mcp", "reason": "went_dead",
         "last_seen": "2026-11-10T18:00:00Z"},
        {"url": "https://leaves/mcp", "reason": "gone",
         "last_seen": "2026-11-10T18:00:00Z"},
    ]
    # history survives: the endpoint that left is still in last_seen
    assert out["last_seen"]["https://leaves/mcp"] == {
        "at": "2026-11-10T18:00:00Z", "state": "not_dead"}


def test_a_dead_endpoint_does_not_die_twice(tmp_path):
    path = tmp_path / "snap.json"
    delta.record(path, urls=["https://dead/mcp"],
                 dead_pairs=[["https://dead/mcp", "D"]], dead_total=1,
                 now="2026-11-10T18:00:00Z")
    out = delta.record(path, urls=["https://dead/mcp"],
                       dead_pairs=[["https://dead/mcp", "D"]], dead_total=1,
                       now="2026-11-10T19:00:00Z")
    assert out["died"] == []


def test_stale_snapshot_is_replaced_not_merged_into_membership(tmp_path):
    """An endpoint that leaves and comes back is 'added' again — membership is
    per snapshot, history is not."""
    path = tmp_path / "snap.json"
    delta.record(path, urls=["https://x/mcp"], dead_pairs=[], dead_total=0,
                 now="2026-11-10T18:00:00Z")
    delta.record(path, urls=[], dead_pairs=[], dead_total=0,
                 now="2026-11-10T19:00:00Z")
    out = delta.record(path, urls=["https://x/mcp"], dead_pairs=[], dead_total=0,
                       now="2026-11-10T20:00:00Z")
    assert [a["url"] for a in out["added"]] == ["https://x/mcp"]
    assert out["died"] == []


def test_corrupt_snapshot_starts_a_new_history_and_says_so(tmp_path, caplog):
    path = tmp_path / "snap.json"
    path.write_text("{not json", encoding="utf-8")
    with caplog.at_level("WARNING"):
        out = delta.record(path, urls=["https://a/mcp"], dead_pairs=[],
                           dead_total=0, now="2026-11-10T18:00:00Z")
    assert out["first_snapshot"] is True
    assert "unreadable" in caplog.text
    assert json.loads(path.read_text())["seen"]["https://a/mcp"]["present"] is True


def test_malformed_dead_rows_are_counted_not_dropped_silently(tmp_path, caplog):
    path = tmp_path / "snap.json"
    with caplog.at_level("WARNING"):
        out = delta.record(path, urls=["https://a/mcp"],
                           dead_pairs=[["https://a/mcp", "A"], "junk", {}],
                           dead_total=1, now="2026-11-10T18:00:00Z")
    assert out["dead"] == [{"url": "https://a/mcp", "name": "A"}]
    assert "not [url, name]" in caplog.text


def test_dead_list_cap_is_disclosed(tmp_path):
    path = tmp_path / "snap.json"
    capped = delta.record(path, urls=["https://a/mcp"], dead_pairs=[],
                          dead_total=4889, now="2026-11-10T18:00:00Z")
    assert capped["coverage"]["dead_list_cap"] == delta.DEAD_LIST_CAP
    assert capped["coverage"]["dead_list_truncated"] is True
    small = delta.record(path, urls=["https://a/mcp"], dead_pairs=[],
                         dead_total=3, now="2026-11-10T19:00:00Z")
    assert small["coverage"]["dead_list_truncated"] is False


def test_last_seen_is_capped_and_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(delta, "LAST_SEEN_CAP", 2)
    out = delta.record(tmp_path / "snap.json",
                       urls=["https://a/mcp", "https://b/mcp", "https://c/mcp"],
                       dead_pairs=[], dead_total=0, now="2026-11-10T18:00:00Z")
    assert len(out["last_seen"]) == 2
    assert out["last_seen_truncated"] is True


# ── route: the paid door and the free door ───────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    tmp = tempfile.mkdtemp()
    monkeypatch.setenv("AGENT_LEDGER_DATA", tmp)
    import ledger_engine, workspace_engine, identity, metrics
    import routes_satellite, routes_paid, routes_billing, api_server
    for mod in (workspace_engine, ledger_engine, identity, metrics,
                routes_satellite, routes_paid, routes_billing, api_server):
        importlib.reload(mod)
    from fastapi.testclient import TestClient
    yield TestClient(api_server.app), tmp
    shutil.rmtree(tmp, ignore_errors=True)


def _paid(monkeypatch, tx="0xTX1", recipient=None):
    def fake(request, route_key=""):
        return {"verified": True, "payer_wallet": "0xBUYER", "tx_hash": tx,
                "recipient": recipient, "amount": "100000", "asset": "USDC",
                "network": "eip155:8453",
                "settlement_headers": {"PAYMENT-RESPONSE": "abc"},
                "unpaid_response": None}
    monkeypatch.setattr("x402_verify.verify_payment", fake)


def _feeds(monkeypatch, census=None, endpoints=None, alerts=None):
    """Fake the three upstream feeds the paid census reads, keyed by URL."""
    census = census if census is not None else {
        "total": 3, "alive": 1, "dead": 1, "unknown": 1, "pct_alive": 33.3}
    endpoints = endpoints if endpoints is not None else {
        "count": 3, "endpoints": ["https://a/mcp", "https://b/mcp",
                                  "https://c/mcp"]}
    alerts = alerts if alerts is not None else {
        "status": "dead_endpoints", "count": 1,
        "dead": [["https://b/mcp", "B"]]}
    calls = {"n": 0}

    def fake_get(url, timeout=15):
        calls["n"] += 1
        if url.endswith("/v1/census"):
            return census, None
        if url.endswith("/v1/endpoints"):
            return endpoints, None
        if url.endswith("/v1/alerts"):
            return alerts, None
        return None, "unexpected url"
    monkeypatch.setattr("routes_satellite._get_json", fake_get)
    return calls


def test_paid_census_sells_history_beside_the_totals(client, monkeypatch):
    c, data_dir = client
    _paid(monkeypatch)
    _feeds(monkeypatch)
    r = c.get("/api/x402/agent-watch/census", headers={"X-PAYMENT": "signed"})
    assert r.status_code == 200, r.text
    body = r.json()
    # the five free totals are still there, unchanged in content
    assert body["census"] == {"total": 3, "alive": 1, "dead": 1, "unknown": 1,
                              "pct_alive": 33.3}
    # and the paid delta the free route structurally cannot give
    assert [a["url"] for a in body["added"]] == [
        "https://a/mcp", "https://b/mcp", "https://c/mcp"]
    assert body["died"] == []
    assert set(body["last_seen"]) == {"https://a/mcp", "https://b/mcp",
                                      "https://c/mcp"}
    assert body["dead"] == [{"url": "https://b/mcp", "name": "B"}]
    assert body["first_snapshot"] is True
    assert len(r.content) > 91, "paid payload must exceed totals-only size"
    # the snapshot landed under this deployment's data dir
    assert (Path(data_dir) / delta.SNAPSHOT_NAME).exists()


def test_second_paid_call_diffs_against_the_first(client, monkeypatch):
    c, _ = client
    _feeds(monkeypatch)
    _paid(monkeypatch, tx="0xFIRST")
    first = c.get("/api/x402/agent-watch/census", headers={"X-PAYMENT": "p1"})
    assert first.status_code == 200
    _paid(monkeypatch, tx="0xSECOND")
    _feeds(monkeypatch,
           endpoints={"count": 2, "endpoints": ["https://a/mcp",
                                                "https://new/mcp"]},
           alerts={"status": "dead_endpoints", "count": 0, "dead": []})
    second = c.get("/api/x402/agent-watch/census", headers={"X-PAYMENT": "p2"})
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["first_snapshot"] is False
    assert [a["url"] for a in body["added"]] == ["https://new/mcp"]
    assert sorted(d["url"] for d in body["died"]) == [
        "https://b/mcp", "https://c/mcp"]
    assert body["last_seen"]["https://b/mcp"]["at"] == first.json()["snapshot_at"]


def test_free_census_is_byte_for_byte_the_five_totals(client, monkeypatch):
    """The free route is the funnel: it must NOT grow a delta, and it must not
    touch the stored history."""
    c, data_dir = client
    monkeypatch.setattr("routes_satellite._get_json", lambda url, timeout=15: (
        {"total": 3, "alive": 1, "dead": 1, "unknown": 1, "pct_alive": 33.3,
         "pct_dead": 33.3, "pct_unknown": 33.3, "seeded": True}, None))
    r = c.get("/api/agent-watch/census")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "census": {
        "total": 3, "alive": 1, "dead": 1, "unknown": 1, "pct_alive": 33.3}}
    assert not (Path(data_dir) / delta.SNAPSHOT_NAME).exists()


def test_paid_census_takes_no_cursor_parameter():
    """No ?since / no query parameter at all: the service keeps the snapshots."""
    import routes_paid
    routes = [r for r in routes_paid.router.routes
              if getattr(r, "path", "").endswith("/x402/agent-watch/census")]
    assert routes, "the paid census route vanished"
    for route in routes:
        assert route.dependant.query_params == []  # pyright: ignore[reportAttributeAccessIssue]


def test_registry_feed_failure_is_502_and_releases_the_payment(client, monkeypatch):
    """A settled payment whose resource failed must not be cached as an error:
    the same payment retries and is re-served."""
    c, _ = client
    _paid(monkeypatch, tx="0xRETRY")
    monkeypatch.setattr("routes_satellite._get_json",
                        lambda url, timeout=15: (None, "upstream unreachable"))
    r1 = c.get("/api/x402/agent-watch/census", headers={"X-PAYMENT": "p"})
    assert r1.status_code == 502
    assert r1.json()["error"]["code"] == "upstream_unreachable"
    calls = _feeds(monkeypatch)
    r2 = c.get("/api/x402/agent-watch/census", headers={"X-PAYMENT": "p"})
    assert r2.status_code == 200, r2.text
    assert calls["n"] == 3, "the retry must hit the feeds, not a cached error"
