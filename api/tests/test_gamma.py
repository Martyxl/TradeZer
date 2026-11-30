"""Testy gamma snapshot endpointů (GET celý/per-ticker + POST ingest s tokenem)."""
import importlib.util
import os
from pathlib import Path

import pytest

os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["ANTHROPIC_API_KEY"] = "test-key"
os.environ["INTERNAL_API_TOKEN"] = "test-token"

from httpx import AsyncClient, ASGITransport
from app.main import app
from app.db.base import Base
from app.db.engine import engine


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


_PAYLOAD = {
    "generated": "2026-09-19T10:00:00+00:00",
    "instruments": {
        "NQ": {"underlying": "QQQ", "spot": 480.0, "net_gex": 1.2e9,
               "regime": "positive", "flip": 472.5, "call_wall": 500, "put_wall": 460,
               "profile": [{"strike": 480, "gex": 3.3e8}], "contracts": 1200},
    },
}


@pytest.mark.asyncio
async def test_get_empty():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.get("/api/gamma")
    assert resp.status_code == 200
    assert resp.json()["instruments"] == {}


@pytest.mark.asyncio
async def test_ingest_requires_auth():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/gamma/ingest", json=_PAYLOAD)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_roundtrip_and_per_ticker():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        ing = await client.post("/api/gamma/ingest", json=_PAYLOAD,
                                headers={"X-Internal-Token": "test-token"})
        assert ing.status_code == 200
        assert ing.json()["instruments"] == 1

        full = await client.get("/api/gamma")
        assert full.json()["instruments"]["NQ"]["regime"] == "positive"

        one = await client.get("/api/gamma?ticker=nq")
        body = one.json()
    assert body["ticker"] == "NQ"
    assert body["instrument"]["call_wall"] == 500
    # neznámý ticker → instrument None, ne chyba
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        miss = await client.get("/api/gamma?ticker=ZZZ")
    assert miss.json()["instrument"] is None


@pytest.mark.asyncio
async def test_ingest_rejects_missing_instruments():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/gamma/ingest", json={"foo": 1},
                                 headers={"X-Internal-Token": "test-token"})
    assert resp.json()["status"] == "error"


_AUTH = {"X-Internal-Token": "test-token"}


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [{}, {"NQ": None}, {"NQ": {}, "ES": None}])
async def test_empty_ingest_keeps_last_good_snapshot(empty):
    """Výpadek zdroje (všechny chainy selhaly) nesmí smazat poslední dobrý snapshot."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/gamma/ingest", json=_PAYLOAD, headers=_AUTH)).status_code == 200
        resp = await client.post("/api/gamma/ingest", headers=_AUTH, json={
            "generated": "2026-11-30T21:00:37+00:00", "instruments": empty})
        assert resp.status_code == 422
        full = (await client.get("/api/gamma")).json()
    assert full["generated"] == _PAYLOAD["generated"]
    assert full["instruments"] == _PAYLOAD["instruments"]


@pytest.mark.asyncio
async def test_empty_ingest_without_snapshot_stores_nothing():
    """Bez předchozího snapshotu zůstává `generated` null (karta ukáže „čeká na data“)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post("/api/gamma/ingest", json={"instruments": {}}, headers=_AUTH)
        assert resp.status_code == 422
        assert (await client.get("/api/gamma")).json()["generated"] is None


@pytest.fixture
def scanner():
    path = Path(__file__).resolve().parents[2] / "data" / "gamma_scan.py"
    spec = importlib.util.spec_from_file_location("gamma_scan", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_scan(scanner, monkeypatch, tmp_path, chain):
    """Spustí scan --push bez sítě; vrátí (exit kód, pushnuté payloady, cesta k souboru)."""
    out = tmp_path / "gamma.json"
    out.write_text("posledni dobry", encoding="utf-8")
    pushed = []
    monkeypatch.setattr(scanner, "OUT", out)
    monkeypatch.setattr(scanner, "_load_chain", lambda symbol: chain)
    monkeypatch.setattr(scanner, "_push", lambda base, payload: pushed.append(payload))
    monkeypatch.setattr("sys.argv", ["gamma_scan.py", "--push"])
    return scanner.main(), pushed, out


def test_scanner_without_data_neither_pushes_nor_overwrites(scanner, monkeypatch, tmp_path):
    code, pushed, out = _run_scan(scanner, monkeypatch, tmp_path, chain=None)
    assert pushed == []
    assert out.read_text(encoding="utf-8") == "posledni dobry"
    assert code == 1


def test_scanner_with_data_pushes(scanner, monkeypatch, tmp_path):
    contract = {"K": 100.0, "oi": 10, "iv": 0.2, "T": 0.05, "kind": "call", "g": 0.01}
    code, pushed, out = _run_scan(scanner, monkeypatch, tmp_path, chain=(100.0, [contract]))
    assert set(pushed[0]["instruments"]) == set(scanner.UNDERLYINGS)
    assert "instruments" in out.read_text(encoding="utf-8")
    assert code == 0
