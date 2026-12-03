"""Našeptávač firem pro Valuation Radar: tolerantní hledání, pořadí, stav v Radaru (bez sítě)."""
import os
from datetime import date

import pytest

os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["ANTHROPIC_API_KEY"] = "test-key"
os.environ["INTERNAL_API_TOKEN"] = "test-token"

from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.db.base import Base
from app.db.engine import engine
from app.db.session import session_context
from app.main import app
from app.valuation import company_search as cs
from app.valuation.models import ValInstrument, ValScoreDaily
from tests._auth import auth_headers

# výřez skutečného SEC company_tickers_exchange.json
RAW = {"fields": ["cik", "name", "ticker", "exchange"], "data": [
    [21344, "COCA COLA CO", "KO", "NYSE"],
    [77476, "PEPSICO INC", "PEP", "Nasdaq"],
    [1650107, "COCA-COLA EUROPACIFIC PARTNERS plc", "CCEP", "Nasdaq"],
    [317540, "Coca-Cola Consolidated, Inc.", "COKE", "Nasdaq"],
    [910631, "COCA COLA FEMSA SAB DE CV", "KOF", "NYSE"],
    [910631, "COCA COLA FEMSA SAB DE CV", "COCSF", "OTC"],
    [1321655, "Palantir Technologies Inc.", "PLTR", "Nasdaq"],
    [320193, "Apple Inc.", "AAPL", "Nasdaq"],
    [51143, "INTERNATIONAL BUSINESS MACHINES CORP", "IBM", "NYSE"],
    [732717, "AT&T INC.", "T", "NYSE"],
    [1, "KOSMOS ENERGY LTD.", "KOS", "NYSE"],
    [1652044, "Alphabet Inc.", "GOOGL", "Nasdaq"],
    [2, "Broken row"],
]}
COS = cs.parse(RAW)
tickers = lambda q, **k: [x["ticker"] for x in cs.search(COS, q, **k)]  # noqa: E731


def test_tolerant_to_spaces_hyphens_case_and_accents():
    for q in ("Cocacola", "coca-cola", "Coca Cola", "COCA COLA", "Cocá-Cola"):
        assert tickers(q)[0] == "KO", q
    for q in ("Pepsi Co", "pepsico", "Pepsi"):
        assert tickers(q)[0] == "PEP", q
    assert tickers("palan")[0] == "PLTR"
    assert tickers("Nestlé") == []
    assert tickers("Google") == ["GOOGL"] and tickers("tsmc") == []      # značka → ticker, jen když ticker existuje


def test_ticker_first_then_prefix():
    assert tickers("KO")[0] == "KO"
    r = tickers("ko")
    assert r[0] == "KO" and {"KOF", "KOS"} <= set(r[1:3])        # přesný ticker, pak tickery začínající na KO
    assert tickers("T")[0] == "T"
    assert tickers("int bus")[0] == "IBM"                 # začátky slov


def test_one_row_per_company_main_listing_over_otc():
    r = tickers("femsa")
    assert r == ["KOF"]
    assert tickers("COCSF") == ["COCSF"]                  # přesný ticker se ukáže i u OTC


def test_radar_bonus_and_limit():
    assert tickers("coca cola", radar={"COKE"})[0] == "COKE"
    assert len(cs.search(COS, "co", limit=3)) == 3
    assert tickers("  ") == []


def test_pretty_names():
    assert cs.pretty("COCA COLA CO") == "Coca Cola Co."
    assert cs.pretty("INTERNATIONAL BUSINESS MACHINES CORP") == "International Business Machines Corp."
    assert cs.pretty("AT&T INC.") == "AT&T Inc."
    assert cs.pretty("ASML HOLDING NV", "ASML") == "ASML Holding NV"
    assert cs.pretty("Palantir Technologies Inc.") == "Palantir Technologies Inc."


@pytest.fixture
async def db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
async def test_search_endpoint_status_and_auth(db, monkeypatch):
    monkeypatch.setattr(cs, "load", lambda: COS)
    async with session_context() as s:
        s.add(ValInstrument(ticker="KO", name="Coca-Cola", in_display_universe=True, active=True))
        s.add(ValScoreDaily(ticker="KO", as_of_date=date.today(), composite_score=50.0, valuation_score=50.0,
                            confidence=1.0, model_version=settings.val_model_version))
        s.add(ValInstrument(ticker="COKE", name="Coca-Cola Consolidated", in_display_universe=True, active=True))
        s.add(ValInstrument(ticker="CCEP", name="CCEP", in_display_universe=False, coverage_note="foreign_ifrs"))
        await s.commit()
    async with _client() as c:
        assert (await c.get("/api/valuation/search?q=coca")).status_code == 401
        h = await auth_headers(c, "s@x.cz")
        items = (await c.get("/api/valuation/search?q=cocacola", headers=h)).json()["items"]
        st = {i["ticker"]: i["status"] for i in items}
        assert items[0]["ticker"] == "KO" and items[0]["name"] == "Coca Cola Co." and items[0]["exchange"] == "NYSE"
        assert st == {"KO": "in_radar", "COKE": "pending", "CCEP": "unsupported", "KOF": "new"}
        assert (await c.get("/api/valuation/search?q=", headers=h)).json()["items"] == []


@pytest.mark.asyncio
async def test_request_by_picked_ticker_is_exact(db, monkeypatch):
    monkeypatch.setattr(cs, "load", lambda: COS)

    async def noop(*a, **k):
        return {}
    monkeypatch.setattr("app.valuation.ingest.ingest_all", noop)
    monkeypatch.setattr("app.valuation.compute.compute_all", noop)
    monkeypatch.setattr("app.valuation.score.score_all", noop)
    monkeypatch.setattr("app.valuation.providers.sec_provider.SECEdgarProvider.taxonomies", lambda self, t: None)
    async with _client() as c:
        h = await auth_headers(c, "r@x.cz", plan="trader")
        r = (await c.post("/api/valuation/request", json={"ticker": "COKE"}, headers=h)).json()
        assert r["ticker"] == "COKE"
        r = (await c.post("/api/valuation/request", json={"query": "coca-cola"}, headers=h)).json()
        assert r["ticker"] == "KO"                                     # dřív se z „coca-cola“ stala COKE
        r = await c.post("/api/valuation/request", json={"ticker": "NESN"}, headers=h)
        assert r.status_code == 404 and "Nestlé" in r.json()["detail"]
