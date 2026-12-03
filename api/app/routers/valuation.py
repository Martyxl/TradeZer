"""Valuation Radar API. Konvence repa: /api/valuation, bez verzování.

Čte jen z DB (žádné volání providerů z request pathu). Každá response nese
meta (as_of_date, model_version, data_source, disclaimer).
"""
from __future__ import annotations

import json
import time
import urllib.request
from datetime import date, datetime, timedelta

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.db import get_session
from app.models import InvestmentTx, User
from app.routers.admin import _verify_token
from app.routers.auth import require_plan, current_user
from app.valuation import schemas as S

log = structlog.get_logger(__name__)

# Placené moduly: Valuation Radar je od plánu Trader výš (server-side gate).
_TRADER = [Depends(require_plan("trader"))]
from app.valuation.zones import zone, zone_curves, zone_reliability, zone_score
from app.valuation.models import (
    ValRequest, ValFinancials,
    ValGroup, ValInstrument, ValScoreDaily, ValMetricsDaily,
    ValFinancials, ValEstimate, ValEarningsHistory, ValScoreRun, ValPriceDaily,
    ValOverviewSnapshot,
)
from app.valuation.scoring_config import CONF_UNRELIABLE

router = APIRouter(prefix="/api/valuation", tags=["valuation"])


def _meta(as_of: date | None) -> S.Meta:
    return S.Meta(as_of_date=as_of, model_version=settings.val_model_version,
                  data_source=settings.market_data_provider)


async def _latest_score_date(session: AsyncSession) -> date | None:
    return await session.scalar(
        select(func.max(ValScoreDaily.as_of_date)).where(
            ValScoreDaily.model_version == settings.val_model_version)
    )


_sec_tickers_cache: dict = {"data": None, "ts": 0.0}


def _load_sec_tickers() -> dict:
    """SEC mapa ticker→název (cache 24 h). Blokující — volat přes threadpool."""
    now = time.time()
    if _sec_tickers_cache["data"] and now - _sec_tickers_cache["ts"] < 86400:
        return _sec_tickers_cache["data"]
    try:
        req = urllib.request.Request("https://www.sec.gov/files/company_tickers.json",
                                     headers={"User-Agent": settings.sec_user_agent})
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = json.loads(r.read().decode())
        data = {str(v["ticker"]).upper(): (v.get("title") or "")
                for v in raw.values() if v.get("ticker")}
        _sec_tickers_cache.update(data=data, ts=now)
        return data
    except Exception as e:  # noqa: BLE001
        log.warning("SEC tickers fetch fail", error=str(e))
        return _sec_tickers_cache["data"] or {}


def _resolve_ticker(query: str) -> tuple[str, str] | None:
    """Z dotazu (ticker nebo název firmy) vrátí (ticker, název): nejlepší shoda našeptávače
    (tolerantní k mezerám, pomlčkám a diakritice; hlavní kotace má přednost před OTC)."""
    from app.valuation import company_search as cs
    hits = cs.search(cs.load(), query, limit=1)
    if hits:
        return hits[0]["ticker"], hits[0]["name"]
    m = _load_sec_tickers()               # záloha, kdyby seznam s burzami nebyl dostupný
    up = query.strip().upper()
    return (up, m[up]) if up in m else None


def _exact_ticker(ticker: str) -> tuple[str, str] | None:
    """Ticker vybraný v našeptávači — musí přesně existovat."""
    from app.valuation import company_search as cs
    c = cs.find_exact(cs.load(), ticker)
    if c:
        return c.ticker, cs.pretty(c.name, c.ticker)
    m = _load_sec_tickers()
    up = ticker.strip().upper()
    return (up, m[up]) if up in m else None


async def _held_tickers(session: AsyncSession, user_id: int) -> set[str]:
    """Tickery, které uživatel reálně drží (net > 0), vč. base bez burz. suffixu."""
    rows = (await session.execute(
        select(InvestmentTx.symbol, InvestmentTx.tx_type, InvestmentTx.quantity).where(
            InvestmentTx.user_id == user_id, InvestmentTx.symbol.isnot(None),
            InvestmentTx.tx_type.in_(("buy", "sell"))))).all()
    net: dict[str, float] = {}
    for sym, tt, qty in rows:
        net[sym] = net.get(sym, 0) + (qty or 0) * (1 if tt == "buy" else -1)
    held = set()
    for sym, v in net.items():
        if v > 1e-9:
            held.add(sym.upper())
            held.add(sym.split(".")[0].upper())  # OGN.US → OGN (valuation má plain)
    return held


# ---- static routes (před dynamickým /{ticker}) ------------------------------

@router.get("/groups", response_model=S.GroupsResponse, dependencies=_TRADER)
async def groups(session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(ValGroup).order_by(ValGroup.sort_order))).scalars().all()
    return S.GroupsResponse(
        meta=_meta(None),
        groups=[S.GroupOut(key=g.key, label_cs=g.label_cs, label_en=g.label_en,
                           color_hex=g.color_hex, sort_order=g.sort_order) for g in rows],
    )


@router.get("/universe", dependencies=[Depends(_verify_token)])
async def universe(session: AsyncSession = Depends(get_session)):
    """Seznam display tickerů (interní token) — pro cenový backfill scanner na Sparku,
    aby pokrýval všechny zobrazované firmy a percentil nestárl."""
    rows = (await session.execute(
        select(ValInstrument.ticker).where(
            ValInstrument.in_display_universe == True,  # noqa: E712
            ValInstrument.active == True)  # noqa: E712
        .order_by(ValInstrument.ticker))).scalars().all()
    return {"tickers": list(rows)}


@router.post("/analysts/ingest", dependencies=[Depends(_verify_token)])
async def analysts_ingest(payload: dict, session: AsyncSession = Depends(get_session)):
    """Spark (data/analyst_scan.py): {items: [{ticker, price_target, recommendations, revisions, ...}]}."""
    from app.valuation.models import ValAnalyst
    keys = ("price_target", "recommendations", "revisions", "growth", "actions", "holders")
    n = 0
    for it in (payload.get("items") or [])[:300]:
        t = "".join(ch for ch in str(it.get("ticker") or "").upper() if ch.isalnum() or ch in ".-")[:16]
        data = {k: it[k] for k in keys if it.get(k)}
        if not t or not data:
            continue
        row = await session.get(ValAnalyst, t)
        if row is None:
            session.add(ValAnalyst(ticker=t, data={"ticker": t, **data}))
        else:
            row.data = {"ticker": t, **data}
        n += 1
    await session.commit()
    return {"stored": n}


UNSUPPORTED_MSG = {
    "foreign_ifrs": ("{name} je zahraniční emitent a vykazuje podle IFRS (formulář 20-F). Náš současný zdroj dat "
                     "pokrývá jen americké výkazy (US-GAAP), proto ji zatím nespočítáme. Žádost jsme uložili — "
                     "doplní se po přechodu na rozšířený zdroj dat."),
    "no_us_gaap": ("Pro {name} nemáme v dostupném zdroji finanční výkazy, proto ji zatím nespočítáme. "
                   "Žádost jsme uložili."),
}


async def _has_recent_score(session: AsyncSession, ticker: str) -> bool:
    since = date.today() - timedelta(days=7)
    return bool(await session.scalar(select(func.count(ValScoreDaily.ticker)).where(
        ValScoreDaily.ticker == ticker, ValScoreDaily.as_of_date >= since,
        ValScoreDaily.valuation_score.isnot(None))))


@router.get("/search")
async def search_companies(q: str = Query("", max_length=60), _: User = Depends(current_user),
                           session: AsyncSession = Depends(get_session)):
    """Našeptávač pro přidání firmy: ticker nebo název → až 8 firem, u každé stav v Radaru."""
    from app.valuation import company_search as cs
    if len(q.strip()) < 1:
        return {"items": [], "source": "SEC"}
    companies = await run_in_threadpool(cs.load)
    radar_rows = (await session.execute(select(ValInstrument.ticker, ValInstrument.in_display_universe,
                                               ValInstrument.coverage_note))).all()
    radar = {t: (shown, note) for t, shown, note in radar_rows}
    items = cs.search(companies, q, radar={t for t, (shown, _n) in radar.items() if shown})
    since = date.today() - timedelta(days=7)
    scored = set((await session.execute(select(ValScoreDaily.ticker).where(
        ValScoreDaily.ticker.in_([i["ticker"] for i in items] or [""]), ValScoreDaily.as_of_date >= since,
        ValScoreDaily.valuation_score.isnot(None)))).scalars().all())
    for i in items:
        shown, note = radar.get(i["ticker"], (False, None))
        i["status"] = ("unsupported" if note in UNSUPPORTED_MSG else "in_radar" if shown and i["ticker"] in scored
                       else "pending" if shown else "new")
    return {"items": items, "source": "SEC"}


@router.post("/request")
async def request_ticker(payload: dict, user: User = Depends(current_user),
                         session: AsyncSession = Depends(get_session)):
    """Přidání akcie na přání. Radar je společný pro všechny: když firma už je spočítaná, nic se
    nepřepočítává a uživateli se rovnou zobrazí. Zájem (request_count) = počet RŮZNÝCH uživatelů.
    Firmy mimo pokrytí zdroje (zahraniční emitenti s IFRS) se nespočítají, ale žádost se uloží."""
    picked = str(payload.get("ticker") or "").strip()      # vybráno v našeptávači → přesný ticker
    query = (payload.get("query") or "").strip()
    if not picked and not query:
        raise HTTPException(status_code=400, detail="Zadej ticker nebo název firmy.")
    resolved = await run_in_threadpool(_exact_ticker, picked) if picked else await run_in_threadpool(_resolve_ticker, query)
    if not resolved:
        raise HTTPException(status_code=404, detail=(
            "Firmu jsme v seznamu SEC nenašli. Radar pokrývá firmy, které podávají výkazy americké SEC; "
            "zahraniční firmy bez kotace v USA (např. Nestlé) zatím ne."))
    ticker, name = resolved

    # zajisti community skupinu (FK)
    if await session.scalar(select(ValGroup).where(ValGroup.key == "community")) is None:
        session.add(ValGroup(key="community", label_cs="Na přání", label_en="Community",
                             color_hex="#9184d9", sort_order=99))
        await session.commit()

    new_requester = await session.scalar(select(ValRequest).where(
        ValRequest.user_id == user.id, ValRequest.ticker == ticker)) is None
    if new_requester:
        session.add(ValRequest(user_id=user.id, ticker=ticker))

    inst = await session.get(ValInstrument, ticker)
    newly = inst is None
    if inst is None:
        inst = ValInstrument(ticker=ticker, name=name, group_key="community",
                             in_display_universe=True, in_peer_universe=True, active=True, request_count=0)
        session.add(inst)
    if new_requester:
        inst.request_count = (inst.request_count or 0) + 1
    if not inst.name:
        inst.name = name
    display_name = inst.name or name

    # 1) Mimo pokrytí zdroje → nic nepočítat, jen uložit zájem
    if inst.coverage_note in UNSUPPORTED_MSG:
        await session.commit()
        return {"status": "unsupported", "ticker": ticker, "name": display_name,
                "message": UNSUPPORTED_MSG[inst.coverage_note].format(name=display_name),
                "request_count": inst.request_count, "newly_added": False, "computed": False}

    # 2) Už je v Radaru a spočítaná → jen zobrazit (žádný duplicitní výpočet)
    if not newly and inst.in_display_universe and inst.active and await _has_recent_score(session, ticker):
        await session.commit()
        return {"status": "exists", "ticker": ticker, "name": display_name, "newly_added": False,
                "computed": True, "request_count": inst.request_count,
                "message": f"{ticker} ({display_name}) už v Radaru je — zobrazuji ji."}

    inst.in_display_universe = True
    inst.active = True
    await session.commit()

    # 3) Nová (nebo dosud nespočítaná) firma → best-effort okamžitý výpočet (jinak dopočítá denní běh)
    computed = False
    try:
        from app.valuation.ingest import ingest_all
        from app.valuation.compute import compute_all
        from app.valuation.score import score_all
        await ingest_all(session, tickers=[ticker], force=False, provider_name="sec")
        await compute_all(session, tickers=[ticker])
        r = await score_all(session, tickers=[ticker])
        computed = bool(r.get("scored")) and await _has_recent_score(session, ticker)
        await build_overview_snapshot(session)  # nová firma hned v overview snapshotu
    except Exception as e:  # noqa: BLE001
        log.warning("request ticker ingest best-effort fail", ticker=ticker, error=str(e))

    # 4) Nespočítalo se a nemáme žádné výkazy → zjisti, jestli je firma vůbec v našem zdroji
    if not computed and not await session.scalar(select(func.count(ValFinancials.ticker)).where(
            ValFinancials.ticker == ticker)):
        from app.valuation.providers.sec_provider import SECEdgarProvider
        tax = await run_in_threadpool(SECEdgarProvider().taxonomies, ticker)
        if tax is not None and "us-gaap" not in tax:
            inst.coverage_note = "foreign_ifrs" if "ifrs-full" in tax else "no_us_gaap"
            inst.in_display_universe = False
            await session.commit()
            await build_overview_snapshot(session)
            return {"status": "unsupported", "ticker": ticker, "name": display_name,
                    "message": UNSUPPORTED_MSG[inst.coverage_note].format(name=display_name),
                    "request_count": inst.request_count, "newly_added": newly, "computed": False}

    return {"status": "added", "ticker": ticker, "name": display_name, "newly_added": newly,
            "computed": computed, "request_count": inst.request_count,
            "message": (f"{ticker} ({display_name}) přidáno a spočítáno." if computed
                        else f"{ticker} ({display_name}) přidáno — data se dopočítají při nejbližším denním běhu.")}


async def _compute_overview_rows(session: AsyncSession) -> tuple[date | None, list[dict]]:
    """TĚŽKÝ výpočet (celé tabulky skóre+metrik) → plný seznam položek overview bez
    filtrů. Volá se jen při stavbě snapshotu, NE v hot pathu requestu."""
    version = settings.val_model_version
    all_scores = (await session.execute(select(ValScoreDaily).where(
        ValScoreDaily.model_version == version).order_by(ValScoreDaily.as_of_date.desc()))).scalars().all()
    latest_score: dict[str, ValScoreDaily] = {}
    for s in all_scores:
        latest_score.setdefault(s.ticker, s)
    if not latest_score:
        return None, []
    all_metrics = (await session.execute(select(ValMetricsDaily).where(
        ValMetricsDaily.model_version == version).order_by(ValMetricsDaily.as_of_date.desc()))).scalars().all()
    metrics: dict[str, dict] = {}
    for mr in all_metrics:
        metrics.setdefault(mr.ticker, mr.metrics)
    instruments = {i.ticker: i for i in (await session.execute(
        select(ValInstrument).where(ValInstrument.in_display_universe == True))).scalars().all()}  # noqa: E712
    as_of = max(s.as_of_date for s in latest_score.values())
    rows: list[dict] = []
    for ticker, s in latest_score.items():
        inst = instruments.get(ticker)
        if inst is None:
            continue
        m = metrics.get(ticker, {})
        rows.append({
            "ticker": s.ticker, "name": inst.name, "group_key": inst.group_key,
            "pctile_pe_fwd": m.get("pctile_pe_fwd"),
            "eps_growth_ntm": m.get("eps_growth_ntm") if m.get("eps_growth_ntm") is not None else m.get("eps_yoy_ttm"),
            "growth_basis": "ntm" if m.get("eps_growth_ntm") is not None else ("ttm" if m.get("eps_yoy_ttm") is not None else None),
            "market_cap": m.get("market_cap"), "valuation_score": s.valuation_score,
            "composite_score": s.composite_score, "valuation_verdict": s.valuation_verdict,
            "horizon_verdict": s.horizon_verdict, "bubble_flag": s.bubble_flag, "confidence": s.confidence,
        })
    rows.sort(key=lambda x: (x["composite_score"] if x["composite_score"] is not None else -1), reverse=True)
    return as_of, rows


async def build_overview_snapshot(session: AsyncSession) -> int:
    """Postaví/aktualizuje předpočítaný overview blob (name='latest'). Vrací počet položek."""
    as_of, rows = await _compute_overview_rows(session)
    snap = await session.get(ValOverviewSnapshot, "latest")
    payload = {"items": rows}
    if snap is None:
        session.add(ValOverviewSnapshot(name="latest", as_of_date=as_of, payload=payload))
    else:
        snap.as_of_date = as_of
        snap.payload = payload
    await session.commit()
    return len(rows)


@router.get("/overview", response_model=S.OverviewResponse)
async def overview(
    group: str | None = Query(default=None),
    min_confidence: float = Query(default=0.0, ge=0.0, le=1.0),
    portfolio: bool = Query(default=False, description="Jen tituly z portfolia uživatele"),
    user: User = Depends(require_plan("trader")),
    session: AsyncSession = Depends(get_session),
):
    # Hot path = čtení předpočítaného blobu (ne celé tabulky). Filtry v Pythonu nad
    # malým seznamem. První běh / po deployi snapshot chybí → postaví se (fallback).
    snap = await session.get(ValOverviewSnapshot, "latest")
    if snap is None:
        await build_overview_snapshot(session)
        snap = await session.get(ValOverviewSnapshot, "latest")
    if snap is None:
        return S.OverviewResponse(meta=_meta(None), items=[])

    rows = (snap.payload or {}).get("items", [])
    held = await _held_tickers(session, user.id) if portfolio else None
    items = []
    for r in rows:
        if held is not None and (r.get("ticker") or "").upper() not in held:
            continue
        if group and r.get("group_key") != group:
            continue
        if (r.get("confidence") or 0) < min_confidence:
            continue
        rel, note = zone_reliability(r.get("eps_growth_ntm"), r.get("growth_basis"), r.get("confidence"))
        items.append(S.OverviewItem(**r, zone=zone(r.get("pctile_pe_fwd"), r.get("eps_growth_ntm")),
                                    zone_score=zone_score(r.get("pctile_pe_fwd"), r.get("eps_growth_ntm")),
                                    zone_reliable=rel, zone_note=note))
    return S.OverviewResponse(meta=_meta(snap.as_of_date), items=items, zones=zone_curves())


@router.post("/refresh", response_model=S.RefreshResponse, dependencies=[Depends(_verify_token)])
async def refresh(
    with_ingest: bool = Query(default=False, description="Zahrne i ingest (pomalé, jen mimo Vercel)"),
    tickers: str | None = Query(default=None, description="CSV omezení tickerů (jinak celé peer univerzum)"),
    force: bool = Query(default=False, description="Vynutí re-fetch (obejde dnešní cache)"),
    provider: str | None = Query(default=None, description="Override providera pro tento běh (sec/fmp/yfinance)"),
    session: AsyncSession = Depends(get_session),
):
    """Přepočte metriky a skóre z DB. with_ingest=true navíc stáhne data
    (na Vercelu se do 60s nevejde celé univerzum — pro plný ingest použij CLI/cron)."""
    from app.valuation.compute import compute_all
    from app.valuation.score import score_all

    stages: dict[str, dict] = {}
    tick_list = [t.strip().upper() for t in tickers.split(",")] if tickers else None
    if with_ingest:
        from app.valuation.ingest import ingest_all
        stages["ingest"] = await ingest_all(session, tickers=tick_list, force=force, provider_name=provider)
    # Když je zadán ticker list, scope i compute/score (jinak by přepočet přes celé
    # univerzum přetáhl 60s Vercel limit).
    stages["compute"] = await compute_all(session, tickers=tick_list)
    score_stats = await score_all(session, tickers=tick_list)
    stages["score"] = score_stats
    stages["overview_snapshot"] = {"items": await build_overview_snapshot(session)}
    return S.RefreshResponse(meta=_meta(await _latest_score_date(session)),
                             status="ok", run_id=score_stats.get("run_id"), stages=stages)


def _f(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


@router.post("/prices/ingest", dependencies=[Depends(_verify_token)])
async def prices_ingest(payload: dict, session: AsyncSession = Depends(get_session)):
    """Přijme externě natažené denní ceny (lokální Yahoo backfill / n8n) a upsertne do
    ValPriceDaily. Řeší mezeru, kde FMP free nedává hlubokou historii pro některé firmy.

    Body: {"ticker":"LLY","bars":[{"date":"2015-08-11","open":..,"high":..,"low":..,
    "close":..,"adj_close":..,"volume":..}, ...]}. Vkládá jen chybějící data
    (idempotentní). Přepočet metrik/skóre zvlášť přes POST /refresh?tickers=...
    (with_ingest=false), aby percentil viděl doplněnou historii.
    """
    ticker = (payload.get("ticker") or "").strip().upper()
    bars = payload.get("bars")
    if not ticker or not isinstance(bars, list):
        raise HTTPException(status_code=400, detail="Očekávám body {ticker, bars:[...]}")
    existing = set(await session.scalars(
        select(ValPriceDaily.date).where(ValPriceDaily.ticker == ticker)))
    new_rows, seen = [], set()
    for b in bars:
        raw = (b.get("date") or "")[:10]
        try:
            d = date.fromisoformat(raw)
        except (ValueError, TypeError):
            continue
        if d in existing or d in seen:
            continue
        seen.add(d)
        close = _f(b.get("close"))
        new_rows.append(ValPriceDaily(
            ticker=ticker, date=d, open=_f(b.get("open")), high=_f(b.get("high")),
            low=_f(b.get("low")), close=close,
            adj_close=(_f(b.get("adj_close")) if b.get("adj_close") is not None else close),
            volume=_f(b.get("volume"))))
    if new_rows:
        session.add_all(new_rows)
        await session.commit()
    total = await session.scalar(
        select(func.count()).select_from(ValPriceDaily).where(ValPriceDaily.ticker == ticker))
    return {"status": "ok", "ticker": ticker, "received": len(bars),
            "inserted": len(new_rows), "total_in_db": total}


@router.post("/instruments", dependencies=[Depends(_verify_token)])
async def upsert_instruments(payload: dict, session: AsyncSession = Depends(get_session)):
    """Přidá/aktualizuje instrumenty (ticker list) do dané skupiny + display/peer.

    Body: {"tickers": ["MRK","OGN",...], "group_key": "healthcare", "display": true}
    """
    tickers = [t.strip().upper() for t in payload.get("tickers", []) if t.strip()]
    group_key = payload.get("group_key")
    display = bool(payload.get("display", True))
    added = updated = 0
    for t in tickers:
        inst = await session.get(ValInstrument, t)
        if inst is None:
            session.add(ValInstrument(ticker=t, group_key=group_key,
                                      in_display_universe=display, in_peer_universe=True, active=True))
            added += 1
        else:
            inst.in_display_universe = display
            inst.in_peer_universe = True
            if group_key:
                inst.group_key = group_key
            updated += 1
    await session.commit()
    return {"status": "ok", "added": added, "updated": updated, "tickers": tickers}


@router.post("/seed", dependencies=[Depends(_verify_token)])
async def seed(session: AsyncSession = Depends(get_session)):
    """Naplní val_groups + val_instruments (běžící DB se přes app.db.seed neplní)."""
    from app.db.seed_valuation import seed_valuation
    stats = await seed_valuation(session)
    return {"status": "ok", **stats}


@router.get("/runs/{run_id}", response_model=S.RunOut, dependencies=_TRADER)
async def get_run(run_id: int, session: AsyncSession = Depends(get_session)):
    run = await session.scalar(select(ValScoreRun).where(ValScoreRun.id == run_id))
    if not run:
        raise HTTPException(status_code=404, detail="Run nenalezen")
    return S.RunOut(
        meta=_meta(None), run_id=run.id,
        started_at=str(run.started_at) if run.started_at else None,
        finished_at=str(run.finished_at) if run.finished_at else None,
        tickers_ok=run.tickers_ok, tickers_failed=run.tickers_failed, notes=run.notes,
    )


@router.get("/backtest", dependencies=_TRADER)
async def backtest(session: AsyncSession = Depends(get_session)):
    """Skóre vs. budoucí výnos (1M/3M). Roste s historií skóre."""
    from app.valuation.backtest import run_backtest
    result = await run_backtest(session)
    return {"meta": _meta(await _latest_score_date(session)).model_dump(), **result}


# ---- dynamické routes -------------------------------------------------------

# ---------------------------------------------------------------- výsledky hospodaření

def _parse_utc(v) -> datetime | None:
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _apply_analysis(r, a: dict, act, act_surprise) -> None:
    """Analýza ze Sparku → pole reportu. EPS z tiskové zprávy (upravený, pokud ho firma uvádí — na tom
    základu bývá konsenzus); Nasdaq „eps“ jen jako záloha (u čerstvých výsledků někdy ukazuje loňské číslo)."""
    eps = a.get("eps_adjusted") if a.get("eps_adjusted") is not None else a.get("eps_gaap")
    surprise = None
    if eps is None:
        eps, surprise = act, act_surprise
    if surprise is None and eps is not None and r.eps_estimate:
        surprise = round((eps - r.eps_estimate) / abs(r.eps_estimate) * 100, 2)
    r.eps_actual, r.eps_surprise_pct, r.eps_gaap = eps, surprise, a.get("eps_gaap")
    for k in ("fiscal_period", "revenue", "revenue_yoy_pct", "verdict", "headline_cs", "summary_cs",
              "guidance_cs", "llm_model"):
        setattr(r, k, a.get(k))


@router.post("/earnings/ingest", dependencies=[Depends(_verify_token)])
async def earnings_ingest(payload: dict, session: AsyncSession = Depends(get_session)):
    """Spark worker: nové výsledky (SEC 8-K Item 2.02) + analýza od lokálního modelu na Sparku.
    Tělo: {ticker, accession, accepted_at, url, analysis?, llm_model?, eps_estimate?, eps_actual?, n_estimates?}.
    Idempotentní podle accession; existující report bez analýzy se analýzou doplní."""
    from app.valuation import earnings as E
    from app.valuation.models import ValEarningsReport
    ticker = str(payload.get("ticker") or "").upper()[:12]
    acc = str(payload.get("accession") or "")[:30]
    accepted = _parse_utc(payload.get("accepted_at"))
    if not ticker or not acc or accepted is None:
        raise HTTPException(status_code=422, detail="Chybí ticker / accession / accepted_at")
    a = E.normalize_analysis(payload.get("analysis"), payload.get("llm_model"))
    act, act_surprise = _f(payload.get("eps_actual")), _f(payload.get("eps_surprise_pct"))
    existing = await session.scalar(select(ValEarningsReport).where(ValEarningsReport.accession == acc))
    if existing:
        if a and not existing.headline_cs:
            _apply_analysis(existing, a, act, act_surprise)
            await session.commit()
            await _send_alerts(session, existing)
            return {"status": "analyzed", "id": existing.id, "analyzed": True}
        return {"status": "exists", "id": existing.id, "analyzed": bool(existing.headline_cs)}
    name = (await E.instrument_names(session, [ticker])).get(ticker)
    n_est = payload.get("n_estimates")
    r = ValEarningsReport(
        ticker=ticker, accession=acc, accepted_at=accepted, source_url=str(payload.get("url") or "")[:300] or None,
        eps_estimate=_f(payload.get("eps_estimate")), n_estimates=int(n_est) if str(n_est or "").isdigit() else None,
        related_news=await E.related_news(session, ticker, name, accepted - timedelta(hours=1), accepted + timedelta(hours=2)),
    )
    _apply_analysis(r, a, act, act_surprise)
    session.add(r)
    await session.commit()
    await session.refresh(r)
    await _send_alerts(session, r)
    return {"status": "created", "id": r.id, "analyzed": bool(a)}


@router.post("/earnings/{report_id}/reaction", dependencies=[Depends(_verify_token)])
async def earnings_reaction(report_id: int, payload: dict, session: AsyncSession = Depends(get_session)):
    """Spark worker: průběžná reakce ceny {price_before, price_now}. Po ~45 min od zveřejnění vrátí
    v `explain` podklady, ze kterých Spark napíše „proč trh reaguje“ (→ POST …/explanation)."""
    from app.valuation import earnings as E
    from app.valuation.models import ValEarningsReport
    r = await session.get(ValEarningsReport, report_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Report nenalezen")
    before, now_p = _f(payload.get("price_before")), _f(payload.get("price_now"))
    if before and now_p:
        r.price_before, r.price_now = before, now_p
        r.reaction_pct = round((now_p / before - 1) * 100, 2)
        r.reaction_at = datetime.utcnow()
    name = (await E.instrument_names(session, [r.ticker])).get(r.ticker)
    r.related_news = await E.related_news(session, r.ticker, name, r.accepted_at - timedelta(hours=1),
                                          r.accepted_at + timedelta(hours=30))
    await session.commit()
    await _send_alerts(session, r)   # neutrální report se stane kritickým až výraznou reakcí ceny
    due = (r.reaction_pct is not None and not r.reaction_cs and r.summary_cs
           and datetime.utcnow() - r.accepted_at >= E.REACTION_ANALYSIS_AFTER)
    return {"status": "ok", "reaction_pct": r.reaction_pct, "explained": bool(r.reaction_cs),
            "analyzed": bool(r.headline_cs), "explain": E.reaction_context(r, name) if due else None}


@router.post("/earnings/{report_id}/explanation", dependencies=[Depends(_verify_token)])
async def earnings_explanation(report_id: int, payload: dict, session: AsyncSession = Depends(get_session)):
    """Spark worker: „proč trh reaguje“ napsané lokálním modelem {reaction_cs}."""
    from app.valuation import earnings as E
    from app.valuation.models import ValEarningsReport
    r = await session.get(ValEarningsReport, report_id)
    if r is None:
        raise HTTPException(status_code=404, detail="Report nenalezen")
    text = E._bullets(payload.get("reaction_cs"))[:2000]
    if not text:
        raise HTTPException(status_code=422, detail="Prázdné vysvětlení")
    r.reaction_cs = text
    await session.commit()
    return {"status": "ok", "explained": True}


async def _send_alerts(session: AsyncSession, r) -> None:
    """E-maily odběratelům — best-effort, chyba nesmí shodit příjem dat ze Sparku."""
    from app.valuation import earnings as E
    from app.valuation.earnings_alerts import notify
    try:
        name = (await E.instrument_names(session, [r.ticker])).get(r.ticker)
        await notify(session, r, name)
    except Exception as e:  # noqa: BLE001
        await session.rollback()
        log.error("Earnings alerts failed", ticker=r.ticker, error=str(e)[:300])


@router.get("/earnings/alerts")
async def earnings_alerts_get(user: User = Depends(require_plan("trader")), session: AsyncSession = Depends(get_session)):
    """Nastavení e-mailových upozornění na výsledky hospodaření."""
    from app.valuation.earnings_alerts import sub_out
    from app.valuation.models import ValEarningsAlertSub
    return sub_out(await session.get(ValEarningsAlertSub, user.id), user.email)


@router.put("/earnings/alerts")
async def earnings_alerts_put(payload: dict, user: User = Depends(require_plan("trader")),
                              session: AsyncSession = Depends(get_session)):
    """{enabled, scope: all|portfolio|custom, tickers: [..], only_critical}."""
    from app.valuation import earnings_alerts as A
    from app.valuation.models import ValEarningsAlertSub
    if not user.email:
        raise HTTPException(status_code=422, detail="Účet nemá e-mail — upozornění nejde posílat.")
    scope = payload.get("scope") or "all"
    if scope not in A.SCOPES:
        raise HTTPException(status_code=422, detail="Neplatný rozsah")
    tickers = []
    for t in payload.get("tickers") or []:
        t = "".join(ch for ch in str(t).upper() if ch.isalnum() or ch in ".-")[:12]
        if t and t not in tickers:
            tickers.append(t)
    if scope == "custom" and not tickers:
        raise HTTPException(status_code=422, detail="Vyber aspoň jednu firmu")
    sub = await session.get(ValEarningsAlertSub, user.id)
    if sub is None:
        sub = ValEarningsAlertSub(user_id=user.id, unsubscribe_token=A.new_token())
        session.add(sub)
    sub.enabled = bool(payload.get("enabled", True))
    sub.scope, sub.tickers = scope, tickers[:A.MAX_TICKERS]
    sub.only_critical = bool(payload.get("only_critical", True))
    sub.pre_alerts = bool(payload.get("pre_alerts", True))
    await session.commit()
    return A.sub_out(sub, user.email)


@router.post("/earnings/alerts/test")
async def earnings_alerts_test(user: User = Depends(require_plan("trader")), session: AsyncSession = Depends(get_session)):
    """Zkušební e-mail s posledním vysvětleným reportem (jen na vlastní adresu, max 1× za minutu)."""
    from app.valuation import earnings as E
    from app.valuation.earnings_alerts import notify
    from app.valuation.models import ValEarningsAlertSub, ValEarningsReport
    sub = await session.get(ValEarningsAlertSub, user.id)
    if sub is None or not user.email:
        raise HTTPException(status_code=422, detail="Nejdřív ulož nastavení upozornění.")
    now = time.time()
    if now - _ALERT_TEST_AT.get(user.id, 0) < 60:
        raise HTTPException(status_code=429, detail="Zkušební e-mail jde poslat jednou za minutu.")
    r = await session.scalar(select(ValEarningsReport).where(ValEarningsReport.headline_cs.isnot(None))
                             .order_by(ValEarningsReport.accepted_at.desc()).limit(1))
    if r is None:
        raise HTTPException(status_code=404, detail="Zatím není žádný report k odeslání.")
    _ALERT_TEST_AT[user.id] = now
    name = (await E.instrument_names(session, [r.ticker])).get(r.ticker)
    n = await notify(session, r, name, only_user_id=user.id, force=True)
    if not n:
        raise HTTPException(status_code=502, detail="E-mail se nepodařilo odeslat.")
    return {"status": "sent", "email": user.email, "ticker": r.ticker}


_ALERT_TEST_AT: dict[int, float] = {}


@router.api_route("/earnings/alerts/unsubscribe", methods=["GET", "POST"], response_class=HTMLResponse)
async def earnings_alerts_unsubscribe(token: str = Query(..., min_length=20, max_length=64),
                                      session: AsyncSession = Depends(get_session)):
    """Odhlášení odkazem z e-mailu (bez přihlášení; POST = one-click z poštovního klienta)."""
    from app.valuation.models import ValEarningsAlertSub
    sub = await session.scalar(select(ValEarningsAlertSub).where(ValEarningsAlertSub.unsubscribe_token == token))
    if sub is not None:
        sub.enabled = False
        await session.commit()
    msg = ("Odběr upozornění na výsledky hospodaření je zrušený. Znovu ho zapneš ve Valuation Radaru."
           if sub is not None else "Odkaz není platný (odběr už mohl být zrušen).")
    return HTMLResponse(
        '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>Tradezer — odběr</title><body style="background:#060a0c;color:#e5e7eb;font-family:Inter,Arial,'
        'sans-serif;display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0;padding:16px">'
        f'<div style="max-width:420px;text-align:center"><h2 style="color:#60ff82">Tradezer</h2><p>{msg}</p>'
        '<p><a href="/valuation" style="color:#60ff82">Otevřít Valuation Radar</a></p></div></body>')


@router.post("/earnings/upcoming/ingest", dependencies=[Depends(_verify_token)])
async def earnings_upcoming_ingest(payload: dict, session: AsyncSession = Depends(get_session)):
    """Spark: {items: [{ticker, report_date, time_of_day, eps_estimate, ...}]} — nahradí budoucí termíny
    a pošle upozornění „brzy hlásí“."""
    from datetime import date as _date
    from sqlalchemy import delete
    from app.valuation.earnings_alerts import notify_upcoming
    from app.valuation.models import ValEarningsUpcoming
    today = datetime.utcnow().date()

    def num(v):
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None
    items = []
    for it in (payload.get("items") or [])[:500]:
        try:
            d = _date.fromisoformat(str(it["report_date"])[:10])
            fq = _date.fromisoformat(str(it["fiscal_quarter_end"])[:10]) if it.get("fiscal_quarter_end") else None
        except (KeyError, ValueError):
            continue
        tk = "".join(ch for ch in str(it.get("ticker") or "").upper() if ch.isalnum() or ch in ".-")[:16]
        if not tk or d < today:
            continue
        tod = it.get("time_of_day") if it.get("time_of_day") in ("bmo", "amc") else None
        n = it.get("n_analysts")
        items.append(ValEarningsUpcoming(
            ticker=tk, report_date=d, time_of_day=tod, fiscal_quarter_end=fq,
            eps_estimate=num(it.get("eps_estimate")), eps_low=num(it.get("eps_low")), eps_high=num(it.get("eps_high")),
            eps_year_ago=num(it.get("eps_year_ago")), revenue_estimate=num(it.get("revenue_estimate")),
            revenue_year_ago=num(it.get("revenue_year_ago")), n_analysts=int(n) if str(n or "").isdigit() else None))
    await session.execute(delete(ValEarningsUpcoming).where(ValEarningsUpcoming.report_date >= today))
    seen = set()
    for x in items:
        if (x.ticker, x.report_date) not in seen:
            seen.add((x.ticker, x.report_date))
            session.add(x)
    await session.commit()
    try:
        sent = await notify_upcoming(session)
    except Exception as e:  # noqa: BLE001 — e-maily nesmí shodit příjem dat
        await session.rollback()
        log.error("Earnings pre-alerts failed", error=str(e)[:300])
        sent = 0
    return {"stored": len(seen), "pre_alerts_sent": sent}


@router.get("/earnings/upcoming", dependencies=_TRADER)
async def earnings_upcoming(days: int = Query(default=14, ge=1, le=60), session: AsyncSession = Depends(get_session)):
    """Nadcházející výsledky firem z radaru (termín + konsenzus analytiků)."""
    from datetime import timedelta
    from app.valuation import earnings as E
    from app.valuation.earnings_alerts import report_moment
    from app.valuation.models import ValEarningsUpcoming
    today = datetime.utcnow().date()
    rows = (await session.execute(select(ValEarningsUpcoming).where(
        ValEarningsUpcoming.report_date >= today, ValEarningsUpcoming.report_date <= today + timedelta(days=days))
        .order_by(ValEarningsUpcoming.report_date, ValEarningsUpcoming.ticker))).scalars().all()
    names = await E.instrument_names(session, [r.ticker for r in rows])
    return {"items": [{
        "ticker": r.ticker, "name": names.get(r.ticker), "report_date": r.report_date.isoformat(),
        "time_of_day": r.time_of_day, "at_utc": report_moment(r).isoformat() + "Z",
        "fiscal_quarter_end": r.fiscal_quarter_end.isoformat() if r.fiscal_quarter_end else None,
        "eps_estimate": r.eps_estimate, "eps_low": r.eps_low, "eps_high": r.eps_high, "eps_year_ago": r.eps_year_ago,
        "revenue_estimate": r.revenue_estimate, "revenue_year_ago": r.revenue_year_ago, "n_analysts": r.n_analysts,
    } for r in rows]}


@router.get("/earnings", dependencies=_TRADER)
async def earnings_feed(limit: int = Query(default=30, ge=1, le=100), session: AsyncSession = Depends(get_session)):
    """Nejnovější výsledky hospodaření firem v radaru (s vysvětlením)."""
    from app.valuation import earnings as E
    from app.valuation.models import ValEarningsReport
    rows = (await session.execute(select(ValEarningsReport).order_by(ValEarningsReport.accepted_at.desc())
                                  .limit(limit))).scalars().all()
    names = await E.instrument_names(session, list({r.ticker for r in rows}))
    return {"reports": [E.report_out(r, names.get(r.ticker)) for r in rows]}


@router.get("/{ticker}/earnings", dependencies=_TRADER)
async def ticker_earnings(ticker: str, session: AsyncSession = Depends(get_session)):
    from app.valuation import earnings as E
    from app.valuation.models import ValEarningsReport
    t = ticker.upper()
    rows = (await session.execute(select(ValEarningsReport).where(ValEarningsReport.ticker == t)
                                  .order_by(ValEarningsReport.accepted_at.desc()).limit(12))).scalars().all()
    name = (await E.instrument_names(session, [t])).get(t)
    return {"ticker": t, "reports": [E.report_out(r, name) for r in rows]}


@router.get("/{ticker}/analysts", dependencies=[Depends(require_plan("elite"))])
async def ticker_analysts(ticker: str, session: AsyncSession = Depends(get_session)):
    """Analytici a vlastníci (Twelve Data — licence zatím není → jen Elite, který se zatím neprodává;
    ostatní dostanou 403 a web ukáže zašedlou ukázku). 404, dokud data nejsou."""
    from app.valuation.models import ValAnalyst
    row = await session.get(ValAnalyst, ticker.upper())
    if row is None:
        raise HTTPException(status_code=404, detail="Data analytiků zatím nejsou")
    return {**row.data, "updated_at": row.updated_at.isoformat() + "Z" if row.updated_at else None}


@router.get("/{ticker}/summary", dependencies=_TRADER)
async def ticker_summary(ticker: str, session: AsyncSession = Depends(get_session)):
    """LLM shrnutí nad spočítanými čísly (cache 24 h). Prázdné, když LLM nedostupné."""
    from app.valuation.summary import get_summary
    result = await get_summary(session, ticker)
    return {"meta": _meta(None).model_dump(), **result}


@router.get("/{ticker}/history", response_model=S.HistoryResponse, dependencies=_TRADER)
async def ticker_history(
    ticker: str, days: int = Query(default=365, ge=1, le=1825),
    session: AsyncSession = Depends(get_session),
):
    ticker = ticker.upper()
    cutoff = date.today() - timedelta(days=days)
    rows = (await session.execute(
        select(ValScoreDaily).where(
            ValScoreDaily.ticker == ticker, ValScoreDaily.as_of_date >= cutoff,
            ValScoreDaily.model_version == settings.val_model_version)
        .order_by(ValScoreDaily.as_of_date.asc()))).scalars().all()
    return S.HistoryResponse(
        meta=_meta(rows[-1].as_of_date if rows else None), ticker=ticker,
        points=[S.HistoryPoint(as_of_date=r.as_of_date, valuation_score=r.valuation_score,
                               composite_score=r.composite_score, confidence=r.confidence,
                               bubble_flag=r.bubble_flag) for r in rows],
    )


@router.get("/{ticker}", response_model=S.ValuationDetail, dependencies=_TRADER)
async def ticker_detail(ticker: str, session: AsyncSession = Depends(get_session)):
    ticker = ticker.upper()
    version = settings.val_model_version
    inst = await session.scalar(select(ValInstrument).where(ValInstrument.ticker == ticker))
    score = await session.scalar(select(ValScoreDaily).where(
        ValScoreDaily.ticker == ticker, ValScoreDaily.model_version == version)
        .order_by(ValScoreDaily.as_of_date.desc()).limit(1))
    if inst is None and score is None:
        raise HTTPException(status_code=404, detail=f"Ticker {ticker} nenalezen")

    as_of = score.as_of_date if score else None
    metrics = {}
    if as_of:
        mrow = await session.scalar(select(ValMetricsDaily).where(
            ValMetricsDaily.ticker == ticker, ValMetricsDaily.as_of_date == as_of,
            ValMetricsDaily.model_version == version))
        metrics = mrow.metrics if mrow else {}

    fins = (await session.execute(select(ValFinancials).where(
        ValFinancials.ticker == ticker, ValFinancials.period_type == "Q")
        .order_by(ValFinancials.period_end.desc(), ValFinancials.revision_no.desc()).limit(4))).scalars().all()
    ests = (await session.execute(select(ValEstimate).where(ValEstimate.ticker == ticker)
        .order_by(ValEstimate.as_of_date.desc()).limit(8))).scalars().all()
    earn = (await session.execute(select(ValEarningsHistory).where(ValEarningsHistory.ticker == ticker)
        .order_by(ValEarningsHistory.period_end.desc()).limit(4))).scalars().all()

    drivers = {}
    if score and score.drivers:
        drivers = {k: [S.DriverItem(**d) for d in v] for k, v in score.drivers.items()}

    return S.ValuationDetail(
        meta=_meta(as_of), ticker=ticker,
        name=inst.name if inst else None, group_key=inst.group_key if inst else None,
        valuation_score=score.valuation_score if score else None,
        growth_score=score.growth_score if score else None,
        quality_score=score.quality_score if score else None,
        revision_score=score.revision_score if score else None,
        trend_score=score.trend_score if score else None,
        composite_score=score.composite_score if score else None,
        valuation_verdict=score.valuation_verdict if score else None,
        horizon_verdict=score.horizon_verdict if score else None,
        bubble_flag=score.bubble_flag if score else False,
        confidence=score.confidence if score else None,
        unreliable=bool(score and (score.confidence or 0) < CONF_UNRELIABLE),
        drivers=drivers, metrics=metrics,
        latest_financials=[S.FinancialRow(period_end=f.period_end, period_type=f.period_type,
                                          revenue=f.revenue, net_income=f.net_income,
                                          eps_diluted=f.eps_diluted, operating_income=f.operating_income)
                           for f in fins],
        estimates=[S.EstimateRow(horizon=e.horizon, metric=e.metric, avg=e.avg, low=e.low,
                                 high=e.high, n_analysts=e.n_analysts, year_ago_value=e.year_ago_value)
                   for e in ests],
        earnings_history=[S.EarningsRow(period_end=e.period_end, eps_actual=e.eps_actual,
                                        eps_estimate=e.eps_estimate, surprise_pct=e.surprise_pct)
                          for e in earn],
    )
