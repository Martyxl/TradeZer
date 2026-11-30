"""Monitoring procesů: příjem (token, slučování, retence), přehled podle kategorií, jen admin."""
import os

os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["ANTHROPIC_API_KEY"] = "test-key"
os.environ["INTERNAL_API_TOKEN"] = "test-token"

from datetime import datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient

from app.db.base import Base
from app.db.engine import engine
from app.db.session import session_context
from app.main import app
from app.models import GammaSnapshot, MarketStatsBlob, NewsItem, NewsSource
from app.models.monitor import ProcessEvent
from app.services import monitor_service as svc
from tests._auth import auth_headers

TOKEN = {"X-Internal-Token": "test-token"}
NOW = datetime(2026, 11, 30, 15, 0)          # pondělí, trhy otevřené
WEEKEND = datetime(2026, 11, 28, 15, 0)      # sobota


@pytest.fixture(autouse=True)
async def setup_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def ev(service, kind, message, at, **k):
    return {"service": service, "kind": kind, "message": message, "at": at, **k}


def snap(*services):
    return {"host": {"load": 0.5}, "services": [{"active": "active", "result": "success", **s} for s in services]}


async def _ingest(snapshot, events, now=NOW):
    async with session_context() as s:
        return await svc.ingest(s, snapshot, events, now)


async def _overview(now=NOW):
    async with session_context() as s:
        o = await svc.overview(s, now)
    return o, {p["service"]: p for c in o["categories"] for p in c["processes"]}


@pytest.mark.asyncio
async def test_ingest_needs_token_and_valid_body():
    body = {"services": [], "events": []}
    async with _client() as c:
        assert (await c.post("/api/monitor/ingest", json=body)).status_code == 401
        bad = {"services": [], "events": [ev("a b", "run", "x", "2026-11-30T10:00:00Z")]}
        assert (await c.post("/api/monitor/ingest", json=bad, headers=TOKEN)).status_code == 422
        at = datetime.utcnow().isoformat() + "Z"
        ok = {"services": [{"service": "refresh", "active": "active"}], "events": [ev("refresh", "run", "nových 2", at)]}
        r = await c.post("/api/monitor/ingest", json=ok, headers=TOKEN)
        assert r.status_code == 200 and r.json()["saved"] == 1


@pytest.mark.asyncio
async def test_views_are_admin_only_and_not_cached():
    async with _client() as c:
        for path in ("overview", "events"):
            assert (await c.get(f"/api/admin/monitor/{path}")).status_code == 401
        user = await auth_headers(c, "u@x.cz")
        admin = await auth_headers(c, "a@x.cz", admin=True)
        for path in ("overview", "events"):
            assert (await c.get(f"/api/admin/monitor/{path}", headers=user)).status_code == 403
            r = await c.get(f"/api/admin/monitor/{path}", headers=admin)
            assert r.status_code == 200 and r.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_same_records_merge_and_repeats_are_skipped():
    t = [NOW - timedelta(minutes=m) for m in (9, 6, 3)]
    a = [ev("predictor", "noop", "nic", t[0]), ev("predictor", "noop", "nic", t[1], count=2), ev("predictor", "run", "uloženo 3", t[2])]
    r = await _ingest(snap(), a)
    assert (r["saved"], r["merged"]) == (2, 1)
    r = await _ingest(snap(), a)                       # stejné hlášení znovu
    assert r["saved"] == 0 and r["merged"] == 0
    r = await _ingest(snap(), [ev("predictor", "run", "uloženo 3", NOW)])     # běh se změnou se neslučuje
    assert r["saved"] == 1
    async with session_context() as s:
        rows = await svc.events(s, now=NOW)
    assert [(x["kind"], x["count"]) for x in rows] == [("run", 1), ("run", 1), ("noop", 3)]


@pytest.mark.asyncio
async def test_old_events_are_purged():
    await _ingest(snap(), [ev("refresh", "run", "x", NOW)])
    await _ingest(snap(), [], NOW + timedelta(hours=svc.RETENTION_H + 1))
    async with session_context() as s:
        assert await svc.events(s, hours=72, now=NOW + timedelta(hours=1)) == []
        assert (await s.get(ProcessEvent, 1)) is None


@pytest.mark.asyncio
async def test_states():
    ago = lambda m: NOW - timedelta(minutes=m)  # noqa: E731
    await _ingest(snap({"service": "refresh"}, {"service": "predictor", "busy": True, "activity": "počítá"},
                       {"service": "gamma"}, {"service": "regime"}, {"service": "warm", "active": "inactive"},
                       {"service": "live", "active": "inactive"}, {"service": "statscompute", "active": "inactive", "scheduled": True},
                       {"service": "darkpool", "active": "failed", "result": "exit-code"}, {"service": "vision"}, {"service": "novinka"}),
                  [ev("refresh", "noop", "nic", ago(2)), ev("gamma", "error", "nic nestaženo", ago(10)),
                   ev("regime", "run", "klid", ago(600)), ev("statscompute", "run", "hotovo", ago(300))])
    async with session_context() as s:        # prázdný snímek zapsaný chybným během nesmí chybu zakrýt
        s.add(GammaSnapshot(name="latest", payload="{}", updated_at=ago(9)))
        await s.commit()
    o, p = await _overview()
    got = {k: p[k]["state"] for k in ("refresh", "predictor", "gamma", "regime", "warm", "live", "statscompute", "darkpool", "vision", "novinka", "fund")}
    assert got == {"refresh": "ok", "predictor": "running", "gamma": "error", "regime": "late", "warm": "error", "live": "off",
                   "statscompute": "ok", "darkpool": "error", "vision": "idle", "novinka": "idle", "fund": "unknown"}
    assert p["gamma"]["last_message"] == "nic nestaženo" and p["gamma"]["errors_24h"] == 1
    assert [c["key"] for c in o["categories"]] == ["home", "trading", "invest", "flow", "system"]
    assert o["stale"] is False and o["host"]["load"] == 0.5

    o, p = await _overview(NOW + timedelta(minutes=30))       # Spark mlčí
    assert o["stale"] and {x["state"] for x in p.values()} == {"unknown"}


@pytest.mark.asyncio
async def test_weekend_is_paused_not_broken():
    await _ingest(snap({"service": "refresh", "active": "inactive"}), [], WEEKEND)
    o, p = await _overview(WEEKEND + timedelta(minutes=60))
    assert o["quiet"] and not o["stale"] and p["refresh"]["state"] == "paused"


@pytest.mark.asyncio
async def test_datasets_show_what_was_stored():
    async with session_context() as s:
        src = NewsSource(name="rss_test")
        s.add(src)
        await s.flush()
        for i, h in enumerate((1, 2, 40)):
            s.add(NewsItem(source_id=src.id, external_id=str(i), title="t", url="https://x.cz", published_at=NOW, fetched_at=NOW - timedelta(hours=h)))
        s.add(MarketStatsBlob(name="stats:nq", payload="x" * 5000, updated_at=NOW - timedelta(hours=3)))
        s.add(MarketStatsBlob(name="live:nq", payload="{}", updated_at=NOW))
        await s.commit()
    o, _ = await _overview()
    d = {x["key"]: x for c in o["categories"] for x in c["datasets"]}
    assert d["news"]["count_24h"] == 2 and d["news"]["detail"] == [{"label": "rss_test", "value": "2 nových", "at": "2026-11-30T14:00:00Z"}]
    assert d["stats"]["count_24h"] == 1 and d["stats"]["detail"][0] == {"label": "stats:nq", "value": "5 kB", "at": "2026-11-30T12:00:00Z"}
    assert d["stats_live"]["last_at"] == "2026-11-30T15:00:00Z" and d["gamma"]["last_at"] is None


@pytest.mark.asyncio
async def test_event_filters():
    await _ingest(snap(), [ev("refresh", "run", "a", NOW - timedelta(minutes=5)), ev("refresh", "warn", "b", NOW - timedelta(minutes=4)),
                           ev("fund", "error", "c", NOW - timedelta(minutes=3)), ev("novinka", "run", "d", NOW - timedelta(minutes=2))])
    async with session_context() as s:
        msgs = lambda rows: [r["message"] for r in rows]  # noqa: E731
        assert msgs(await svc.events(s, category="invest", now=NOW)) == ["c"]
        assert msgs(await svc.events(s, category="system", now=NOW)) == ["d"]       # neznámá služba spadá do systému
        assert msgs(await svc.events(s, service="refresh", kinds={"run"}, now=NOW)) == ["a"]


def test_registry_is_consistent():
    keys = {d.key for d in svc._datasets()}
    cats = {k for k, _ in svc.CATEGORIES}
    assert len(svc.BY_SERVICE) == len(svc.PROCS)
    assert all(p.category in cats and (p.dataset is None or p.dataset in keys) for p in svc.PROCS)
    assert all(d.category in cats and hasattr(d.model, d.column) for d in svc._datasets())
