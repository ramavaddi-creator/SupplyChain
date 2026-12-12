"""Tests for the read-only Price Intel connector (backend/mcp_connector.py).

Uses a small SQLite database built from the app's own schema, so no seed run, no network and no Postgres are needed.
Startup events (seeding, the daily ingestion scheduler) are not run: TestClient is used without its context manager.
"""
import json
import sqlite3
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

import database
import mcp_connector as M
from app import app

LAST = date(2026, 12, 10)


def make_db(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(database._SCHEMA_TEMPLATE.replace("{PK}", database._PK_SQLITE))
    cur = conn.cursor()
    cur.execute("INSERT INTO locations (city, state, tier) VALUES ('Hyderabad','Telangana','metro'), ('Pune','Maharashtra','metro')")
    cur.execute("INSERT INTO data_sources (source_name, quality_grade_default) VALUES ('Manual / Seed Synthetic','E'), ('AGMARKNET','A')")
    cur.execute("INSERT INTO product_master (category, commodity, standard_unit) VALUES ('Vegetables','Tomato','kg'), ('Pulses','Toor Dal','kg'), ('Vegetables','Potato','kg'), ('Oils','Old Oil','litre')")
    cur.execute("UPDATE product_master SET active_status=0 WHERE commodity='Old Oil'")
    rows = []
    for i in range(40):  # 40 days, ending at LAST
        d = (LAST - timedelta(days=39 - i)).isoformat()
        # Tomato in Hyderabad: synthetic, rising from 20 to 59 retail; mandi half of retail
        rows += [(d, 1, 1, 1, "local_retail", 20 + i, "E"), (d, 1, 1, 1, "mandi", (20 + i) / 2, "E")]
        # Toor Dal in Hyderabad: real AGMARKNET mandi + real retail, flat 120
        rows += [(d, 2, 1, 2, "local_retail", 120.0, "A"), (d, 2, 1, 2, "mandi", 100.0, "A")]
        # Potato in Pune: half real, half synthetic, falling 30 -> 11
        rows += [(d, 3, 2, 1 if i % 2 else 2, "local_retail", 30 - i * 0.5, "E" if i % 2 else "B")]
    cur.executemany(
        "INSERT INTO price_observations (observation_date, product_id, location_id, source_id, channel, normalized_unit_price, data_quality_score) VALUES (?,?,?,?,?,?,?)",
        rows,
    )
    # a non-FAQ grade row must be ignored
    cur.execute("INSERT INTO price_observations (observation_date, product_id, location_id, source_id, channel, grade, normalized_unit_price, data_quality_score) VALUES (?,1,1,1,'local_retail','Non-FAQ',9999,'E')", (LAST.isoformat(),))
    conn.commit()
    conn.close()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    make_db(path)

    def conn():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        return c

    monkeypatch.setattr(M, "_conn", conn)
    M._hits.clear()
    return path


@pytest.fixture
def on(monkeypatch, db):
    monkeypatch.setenv("MCP_CONNECTOR", "on")
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    return TestClient(app)


def rpc(client, method, params=None, id_=1, headers=None):
    body = {"jsonrpc": "2.0", "method": method, **({"id": id_} if id_ is not None else {}), **({"params": params} if params is not None else {})}
    return client.post("/mcp", json=body, headers=headers or {})


def call(client, name, args=None):
    r = rpc(client, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    return r.json()["result"]


# ------------------------------------------------------------------ switch, auth, protocol

def test_off_by_default_answers_404_like_before(monkeypatch, db):
    monkeypatch.delenv("MCP_CONNECTOR", raising=False)
    c = TestClient(app)
    for method in ("post", "get"):
        r = getattr(c, method)("/mcp")
        assert r.status_code == 404 and r.json() == {"detail": "Not Found"}


def test_optional_bearer_token(monkeypatch, on):
    monkeypatch.setenv("MCP_TOKEN", "s3cret-value-for-tests")
    assert rpc(on, "ping").status_code == 401
    assert rpc(on, "ping", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = rpc(on, "ping", headers={"Authorization": "Bearer s3cret-value-for-tests"})
    assert r.status_code == 200 and r.json()["result"] == {}


def test_protocol_basics(on):
    init = rpc(on, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}).json()
    assert init["result"]["serverInfo"]["name"] == "Price Intel"
    assert rpc(on, "notifications/initialized", {}, id_=None).status_code == 202
    tools = rpc(on, "tools/list").json()["result"]["tools"]
    assert [t["name"] for t in tools] == ["list_items", "price_trend", "latest_alerts"]
    assert all(t["annotations"]["readOnlyHint"] is True and t["annotations"]["openWorldHint"] is False for t in tools)
    assert rpc(on, "resources/list").json()["error"]["code"] == -32601
    assert on.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).status_code == 400
    assert on.post("/mcp", content=b"{not json", headers={"Content-Type": "application/json"}).json()["error"]["code"] == -32700
    assert on.get("/mcp").status_code == 405
    unknown = call(on, "delete_everything")
    assert unknown["isError"] is True


def test_rate_limit(monkeypatch, on):
    monkeypatch.setattr(M, "RATE_PER_MINUTE", 3)
    codes = [rpc(on, "ping").status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]


def test_never_writes(on, db):
    before = sqlite3.connect(db).execute("SELECT COUNT(*) FROM price_observations").fetchone()[0]
    call(on, "list_items"); call(on, "price_trend", {"item": "tomato"}); call(on, "latest_alerts")
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM price_observations").fetchone()[0] == before


# ------------------------------------------------------------------ tools

def test_list_items_carries_evidence(on):
    out = call(on, "list_items")["structuredContent"]
    by = {i["item"]: i for i in out["items"]}
    assert set(by) == {"Tomato", "Toor Dal", "Potato"}, "inactive items are not listed"
    assert by["Tomato"]["evidence"] == "synthetic" and by["Toor Dal"]["evidence"] == "real" and by["Potato"]["evidence"] == "mixed"
    assert by["Tomato"]["latest_date"] == LAST.isoformat() and by["Tomato"]["cities"] == ["Hyderabad"]
    assert by["Tomato"]["unit"] == "₹ per kg"
    assert call(on, "list_items", {"query": "pulses"})["structuredContent"]["items"][0]["item"] == "Toor Dal"
    none = call(on, "list_items", {"query": "saffron"})["structuredContent"]
    assert none["items"] == [] and "unknown" in none["evidence_note"]


def test_price_trend_series_and_summary_are_computed_not_invented(on):
    out = call(on, "price_trend", {"item": "tomato", "days": 7})["structuredContent"]
    assert out["city"] == "Hyderabad" and "No city given" in out["city_note"]
    assert out["evidence"] == "synthetic" and "synthetic sample data, not real prices" in out["evidence_note"]
    assert [p["date"] for p in out["series"]][-1] == LAST.isoformat() and len(out["series"]) == 7
    last = out["series"][-1]
    assert last["retail_price"] == 59 and last["wholesale_price"] == 29.5 and last["evidence"] == "synthetic"
    assert last["sources"] == ["Manual / Seed Synthetic"]
    r = out["summary"]["retail"]
    assert r["first"]["price"] == 53 and r["latest"]["price"] == 59 and r["min"] == 53 and r["max"] == 59
    assert r["change_pct"] == round(100 * 6 / 53, 1)
    assert all(p["retail_price"] != 9999 for p in out["series"]), "non-FAQ grades are left out"


def test_price_trend_real_and_mixed_labels(on):
    real = call(on, "price_trend", {"item": "Toor Dal", "city": "hyderabad"})["structuredContent"]
    assert real["evidence"] == "real" and real["series"][0]["sources"] == ["AGMARKNET"]
    assert real["summary"]["retail"]["change_pct"] == 0.0
    mixed = call(on, "price_trend", {"item": "potato", "city": "Pune", "days": 30})["structuredContent"]
    assert mixed["evidence"] == "mixed"
    assert mixed["summary"]["wholesale"] == {"note": "Not enough data: unknown."}, "no mandi data for potato: says unknown"


def test_price_trend_unknowns_and_bad_input(on):
    assert call(on, "price_trend", {"item": "saffron"})["structuredContent"]["found"] is False
    city = call(on, "price_trend", {"item": "tomato", "city": "Atlantis"})["structuredContent"]
    assert city["found"] is False and "Hyderabad" in city["known_cities"]
    nodata = call(on, "price_trend", {"item": "tomato", "city": "Pune"})["structuredContent"]
    assert nodata["found"] is False and "unknown" in nodata["note"]
    for days in (3, 400, "many"):
        assert call(on, "price_trend", {"item": "tomato", "days": days})["isError"] is True
    assert call(on, "price_trend", {})["isError"] is True


def test_price_trend_caps_points(on, monkeypatch):
    monkeypatch.setattr(M, "MAX_POINTS", 10)
    out = call(on, "price_trend", {"item": "tomato", "days": 40})["structuredContent"]
    assert len(out["series"]) <= 10 and out["series"][-1]["date"] == LAST.isoformat() and "every" in out["sampling"]


def test_latest_alerts_are_computed_and_labelled(on):
    out = call(on, "latest_alerts")["structuredContent"]
    assert "no stored alert records" in out["method"]
    first = out["alerts"][0]
    assert first["item"] == "Potato" and first["change_pct"] < 0, "potato falls fastest in % terms"
    tomato = next(a for a in out["alerts"] if a["item"] == "Tomato")
    assert tomato["from"]["price"] == 52 and tomato["to"]["price"] == 59 and tomato["evidence"] == "synthetic"
    assert next(a for a in out["alerts"] if a["item"] == "Toor Dal")["change_pct"] == 0.0
    hyd = call(on, "latest_alerts", {"city": "Hyderabad", "limit": 1})["structuredContent"]
    assert len(hyd["alerts"]) == 1 and hyd["alerts"][0]["city"] == "Hyderabad"
    assert call(on, "latest_alerts", {"city": "Atlantis"})["structuredContent"]["alerts"] == []
    assert len(call(on, "latest_alerts", {"limit": 99})["structuredContent"]["alerts"]) <= 20


def test_every_answer_has_an_evidence_label(on):
    for name, args in (("list_items", {}), ("price_trend", {"item": "tomato"}), ("latest_alerts", {})):
        out = call(on, name, args)["structuredContent"]
        assert out["evidence"] in ("real", "mixed", "synthetic", "insufficient_evidence"), name
        assert json.loads(json.dumps(out)) == out


def test_robots_allows_reading_the_public_report(on):
    client = on
    r = client.get("/robots.txt")
    assert r.status_code == 200
    assert "Allow: /api/weekly-report" in r.text and "Disallow: /api/export/" in r.text
