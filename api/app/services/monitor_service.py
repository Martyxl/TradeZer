"""Monitoring procesů: příjem hlášení ze Sparku a přehled pro admina podle kategorií menu.

Dva nezávislé pohledy:
  1. procesy  — co hlásí Spark (systemd + journal): co běží, co doběhlo, chyby;
  2. data     — co je skutečně uložené v DB (poslední zápis, počet za 24 h). Funguje i bez Sparku.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import case, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models as M
from app.models.monitor import ProcessEvent, ProcessSnapshot
from app.valuation import models as V
from app.weekend import is_weekend_quiet

HOST = "spark"
RETENTION_H = 72
MAX_EVENTS_PER_INGEST = 500
STALE_MIN = 15            # bez hlášení déle než X min = Spark se nehlásí
STALE_QUIET_MIN = 100     # o víkendu se hlásí jednou za hodinu (Neon smí spát)
LATE_FACTOR, LATE_GRACE_MIN = 2.5, 5
KINDS = {"run", "noop", "warn", "error", "start", "stop"}
COLLAPSE = {"noop", "warn", "error"}

# Kategorie = bloky levého menu (Sidebar.tsx) + systém.
CATEGORIES: list[tuple[str, str]] = [
    ("home", "Dashboard"), ("trading", "Trading"), ("invest", "Investice"), ("flow", "Order Flow"), ("system", "Systém"),
]


@dataclass(frozen=True)
class Proc:
    service: str            # bez prefixu „tradezer-"
    category: str
    page: str               # položka menu
    name: str
    does: str
    every_min: int | None   # jak často má běžet; None = na vyžádání
    dataset: str | None = None      # dataset, který plní (poslední zápis = důkaz běhu)
    optional: bool = False          # vypnutá služba není chyba
    weekdays_only: bool = False


PROCS: list[Proc] = [
    Proc("refresh", "home", "Zprávy", "Stahování zpráv", "RSS a ekonomický kalendář → databáze", 3, "news"),
    Proc("predictor", "home", "Zprávy", "Predikce dopadu zpráv", "gpt-oss vyhodnotí nové zprávy", 2, "predictions"),
    Proc("regime", "home", "Dashboard", "Režim trhu", "VIX, S&P, ropa, zlato + geopolitika", 60, "regime"),
    Proc("gamma", "home", "Dashboard", "Gamma expozice", "Opční řetězce CBOE → GEX úrovně", 60, "gamma"),
    Proc("outlookeval", "home", "Dashboard", "Vyhodnocení výhledu", "Scénáře dne proti skutečnosti", 30, "outlook_eval"),
    Proc("live", "home", "Dashboard", "Živá reakce výhledu", "Průběh scénářů během dne", None, "outlook_live", optional=True),
    Proc("calibrate", "trading", "Historie", "Reakce trhu na zprávy", "Změření pohybu po zprávě (30 min aj.)", 15, "reactions"),
    Proc("edge-live", "trading", "Statistiky", "Dnešní den v číslech", "NQ, YM, zlato proti historii", 2, "stats_live"),
    Proc("statscollect", "trading", "Statistiky", "Sběr 5m svíček", "Yahoo 5m svíčky na Spark", 1440),
    Proc("statscompute", "trading", "Statistiky", "Přepočet statistik a ORB", "Stats, ORB, sezónnost → databáze", 1440, "stats"),
    Proc("vision", "trading", "Deník", "Čtení screenshotů deníku", "Model přečte graf a doplní obchod", None, "journal_jobs"),
    Proc("portfolio-quotes", "invest", "Investice", "Ceny portfolia", "Kurzy držených titulů a měn", 60, "quotes"),
    Proc("fund", "invest", "TRADEZER investuje", "AI fond", "Přecenění každou hodinu, rozhodnutí denně", 60, "fund"),
    Proc("valuation-prices", "invest", "Valuation Radar", "Denní ceny firem", "Yahoo denní svíčky sledovaných firem", 1440),
    Proc("earnings", "invest", "Valuation Radar", "Výsledky firem", "SEC 8-K, vysvětlení, upozornění", 360, "earnings"),
    Proc("analysts", "invest", "Valuation Radar", "Doporučení analytiků", "Cílové ceny a doporučení", 1440, "analysts", optional=True),
    Proc("discovery", "invest", "Discovery", "Discovery sken", "Yahoo + Finnhub, kandidáti", 360, "discovery"),
    Proc("smartmoney", "invest", "Smart Money", "Insideři", "SEC Form 4", 120, "smart_money"),
    Proc("funds", "invest", "Smart Money", "Fondy 13F a 13D/G", "SEC portfolia velkých fondů", 360, "smart_money"),
    Proc("darkpool", "invest", "Dark Pool", "Dark pool objemy", "FINRA ATS, týdenní data", 1440, "darkpool"),
    Proc("help", "system", "Pomocník", "Chatovací pomocník", "Otázky z webu → lokální model", None, "help"),
    Proc("warm", "system", "Web", "Zahřívání cache", "Dashboard a fond v CDN", 15),
    Proc("weekend", "system", "Spark", "Víkendový útlum", "Zastavuje a spouští smyčky", 10),
    Proc("monitor", "system", "Spark", "Hlášení monitoringu", "Posílá tento přehled", None),
]
BY_SERVICE = {p.service: p for p in PROCS}


@dataclass(frozen=True)
class DataSet:
    key: str
    category: str
    page: str
    name: str
    model: type
    column: str
    where: object | None = None


def _datasets() -> list[DataSet]:
    B = M.MarketStatsBlob
    return [
        DataSet("news", "home", "Zprávy", "Zprávy", M.NewsItem, "fetched_at"),
        DataSet("predictions", "home", "Zprávy", "Predikce zpráv", M.NewsPrediction, "created_at"),
        DataSet("bias", "home", "Dashboard", "Denní bias", M.DailyBias, "snapshot_at"),
        DataSet("regime", "home", "Dashboard", "Režim trhu", M.RegimeSnapshot, "updated_at"),
        DataSet("gamma", "home", "Dashboard", "Gamma snímek", M.GammaSnapshot, "updated_at"),
        DataSet("outlook", "home", "Dashboard", "Výhled dne", M.DailyOutlook, "created_at"),
        DataSet("outlook_eval", "home", "Dashboard", "Vyhodnocené scénáře", M.OutlookEval, "created_at"),
        DataSet("outlook_live", "home", "Dashboard", "Živý průběh výhledu", M.OutlookLive, "updated_at"),
        DataSet("reactions", "trading", "Historie", "Změřené reakce trhu", M.MarketReaction, "recorded_at"),
        DataSet("stats", "trading", "Statistiky", "Statistiky a ORB", B, "updated_at", ~B.name.like("live:%")),
        DataSet("stats_live", "trading", "Statistiky", "Dnešní den v číslech", B, "updated_at", B.name.like("live:%")),
        DataSet("journal_jobs", "trading", "Deník", "Úlohy čtení screenshotů", M.JournalAnalysisJob, "updated_at"),
        DataSet("quotes", "invest", "Investice", "Kurzy portfolia", M.InvestmentQuote, "updated_at"),
        DataSet("fund", "invest", "TRADEZER investuje", "Stav fondu", M.FundState, "as_of"),
        DataSet("val_financials", "invest", "Valuation Radar", "Fundamenty firem", V.ValFinancials, "ingested_at"),
        DataSet("val_scores", "invest", "Valuation Radar", "Skóre firem", V.ValScoreDaily, "computed_at"),
        DataSet("earnings", "invest", "Valuation Radar", "Kalendář výsledků", V.ValEarningsUpcoming, "updated_at"),
        DataSet("earnings_reports", "invest", "Valuation Radar", "Výsledky firem (8-K)", V.ValEarningsReport, "created_at"),
        DataSet("analysts", "invest", "Valuation Radar", "Analytici", V.ValAnalyst, "updated_at"),
        DataSet("discovery", "invest", "Discovery", "Discovery snímek", M.DiscoverySnapshot, "updated_at"),
        DataSet("smart_money", "invest", "Smart Money", "Insideři a fondy", M.SmartMoneySnapshot, "updated_at"),
        DataSet("darkpool", "invest", "Dark Pool", "Dark pool snímek", M.DarkPoolSnapshot, "updated_at"),
        DataSet("help", "system", "Pomocník", "Odpovědi pomocníka", M.HelpChatMessage, "answered_at"),
        DataSet("mail", "system", "Pošta", "Pošta", M.MailMessage, "created_at"),
    ]


def _utc(dt: datetime) -> datetime:
    """Na naivní UTC (tak jsou časy v DB)."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _iso(dt: datetime | None) -> str | None:
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


# ── příjem ───────────────────────────────────────────────────────────────────
async def ingest(session: AsyncSession, snapshot: dict, events: list[dict], now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    row = await session.get(ProcessSnapshot, HOST)
    text = json.dumps(snapshot, ensure_ascii=False, default=str)
    if row:
        row.payload, row.updated_at = text, now
    else:
        session.add(ProcessSnapshot(host=HOST, payload=text, updated_at=now))

    events = sorted((e for e in events if e["kind"] in KINDS), key=lambda e: e["at"])[:MAX_EVENTS_PER_INGEST]
    services = {e["service"] for e in events}
    last: dict[str, ProcessEvent] = {}
    if services:
        newest = (select(ProcessEvent.service, func.max(ProcessEvent.id).label("mid"))
                  .where(ProcessEvent.service.in_(services)).group_by(ProcessEvent.service).subquery())
        for e in (await session.scalars(select(ProcessEvent).join(newest, ProcessEvent.id == newest.c.mid))).all():
            last[e.service] = e
    saved = merged = skipped = 0
    for e in events:
        at = _utc(e["at"])
        if at < now - timedelta(hours=RETENTION_H) or at > now + timedelta(minutes=10):
            skipped += 1
            continue
        prev = last.get(e["service"])
        if prev and at < prev.last_at or (prev and at == prev.last_at and prev.message == e["message"]):
            skipped += 1          # už máme (hlášení se opakovalo)
            continue
        if prev and prev.kind == e["kind"] and e["kind"] in COLLAPSE and prev.message == e["message"]:
            prev.count += max(1, int(e.get("count") or 1))
            prev.last_at = at
            merged += 1
            continue
        ev = ProcessEvent(service=e["service"], kind=e["kind"], message=e["message"], at=at, last_at=at,
                          count=max(1, int(e.get("count") or 1)), duration_s=e.get("duration_s"))
        session.add(ev)
        last[e["service"]] = ev
        saved += 1
    await session.execute(delete(ProcessEvent).where(ProcessEvent.last_at < now - timedelta(hours=RETENTION_H)))
    await session.commit()
    return {"status": "ok", "saved": saved, "merged": merged, "skipped": skipped}


# ── přehled ──────────────────────────────────────────────────────────────────
def proc_state(p: Proc, svc: dict | None, *, stale: bool, quiet: bool, last_ok: datetime | None,
               last_err: datetime | None, last_run: datetime | None, now: datetime) -> tuple[str, str]:
    """(stav, vysvětlení). Stavy: running ok idle late error paused off unknown."""
    if stale:
        return "unknown", "Spark se nehlásí"
    if svc is None:
        return ("off", "Služba není nainstalovaná") if p.optional else ("unknown", "Služba se nehlásí")
    active = svc.get("active")
    if active == "failed" or svc.get("result") not in (None, "", "success"):
        return "error", f"Služba skončila chybou ({svc.get('result') or 'failed'})"
    scheduled = svc.get("scheduled", False)       # spouští ji timer, mezi běhy je neaktivní
    if active != "active" and active != "activating" and not scheduled:
        if quiet:
            return "paused", "Víkendový útlum"
        return ("off", "Vypnutá záměrně") if p.optional else ("error", "Služba neběží")
    if svc.get("busy"):
        return "running", svc.get("activity") or "Právě pracuje"
    # jen proti běhům z logu: i chybný běh mohl do DB něco zapsat (prázdný snímek)
    if last_err and (last_run is None or last_err > last_run):
        return "error", "Poslední běh skončil chybou"
    if p.every_min and last_ok and not quiet:
        age = (now - last_ok).total_seconds() / 60
        if age > p.every_min * LATE_FACTOR + LATE_GRACE_MIN:
            return "late", f"Poslední běh před {_age(age)}, má běžet po {_age(p.every_min)}"
    if last_ok is None:
        return "idle", "Běží, zatím bez záznamu" if p.every_min else "Čeká na práci"
    return "ok", "V pořádku" if p.every_min else "Čeká na práci"


def _age(minutes: float) -> str:
    if minutes < 90:
        return f"{round(minutes)} min"
    if minutes < 60 * 48:
        return f"{round(minutes / 60)} h"
    return f"{round(minutes / 1440)} dny"


async def _dataset_rows(session: AsyncSession, now: datetime) -> dict[str, dict]:
    day = now - timedelta(hours=24)
    out: dict[str, dict] = {}
    for d in _datasets():
        col = getattr(d.model, d.column)
        q = select(func.max(col), func.sum(case((col >= day, 1), else_=0)))
        if d.where is not None:
            q = q.where(d.where)
        last, n = (await session.execute(q)).one()
        out[d.key] = {"key": d.key, "category": d.category, "page": d.page, "name": d.name,
                      "last_at": last, "count_24h": int(n or 0), "detail": []}

    news = (await session.execute(
        select(M.NewsSource.name, func.count(M.NewsItem.id), func.max(M.NewsItem.fetched_at))
        .join(M.NewsItem, M.NewsItem.source_id == M.NewsSource.id).where(M.NewsItem.fetched_at >= day)
        .group_by(M.NewsSource.name).order_by(func.count(M.NewsItem.id).desc()))).all()
    out["news"]["detail"] = [{"label": n, "value": f"{c} nových", "at": _iso(t)} for n, c, t in news]
    blobs = (await session.execute(select(M.MarketStatsBlob.name, func.length(M.MarketStatsBlob.payload),
                                          M.MarketStatsBlob.updated_at).order_by(M.MarketStatsBlob.name))).all()
    for name, size, at in blobs:
        key = "stats_live" if name.startswith("live:") else "stats"
        out[key]["detail"].append({"label": name, "value": f"{max(1, round((size or 0) / 1024))} kB", "at": _iso(at)})
    runs = (await session.scalars(select(V.ValScoreRun).order_by(V.ValScoreRun.id.desc()).limit(3))).all()
    out["val_scores"]["detail"] = [
        {"label": "přepočet skóre", "value": f"{r.tickers_ok} firem, chyb {r.tickers_failed}"
         + ("" if r.finished_at else " · nedokončeno"), "at": _iso(r.finished_at or r.started_at)} for r in runs]
    return out


async def overview(session: AsyncSession, now: datetime | None = None) -> dict:
    now = now or datetime.utcnow()
    quiet = is_weekend_quiet(now.replace(tzinfo=timezone.utc))
    day = now - timedelta(hours=24)
    snap = await session.get(ProcessSnapshot, HOST)
    payload = json.loads(snap.payload) if snap else {}
    stale_min = STALE_QUIET_MIN if quiet else STALE_MIN
    stale = snap is None or now - snap.updated_at > timedelta(minutes=stale_min)
    services = {s["service"]: s for s in payload.get("services", [])}

    agg: dict[str, dict] = {}
    for service, kind, cnt, cnt24, last in (await session.execute(
            select(ProcessEvent.service, ProcessEvent.kind, func.sum(ProcessEvent.count),
                   func.sum(case((ProcessEvent.last_at >= day, ProcessEvent.count), else_=0)), func.max(ProcessEvent.last_at))
            .group_by(ProcessEvent.service, ProcessEvent.kind))).all():
        agg.setdefault(service, {})[kind] = {"n24": int(cnt24 or 0), "last": last}
    last_msg: dict[str, str] = {}
    newest = (select(ProcessEvent.service, func.max(ProcessEvent.id).label("mid"))
              .where(ProcessEvent.kind.in_(("run", "error"))).group_by(ProcessEvent.service).subquery())
    for e in (await session.scalars(select(ProcessEvent).join(newest, ProcessEvent.id == newest.c.mid))).all():
        last_msg[e.service] = e.message

    data = await _dataset_rows(session, now)
    procs = list(PROCS) + [Proc(s, "system", "Spark", s, "Nezařazená služba", None, optional=True)
                           for s in sorted(services) if s not in BY_SERVICE]
    cats = {k: {"key": k, "title": t, "processes": [], "datasets": []} for k, t in CATEGORIES}
    totals: dict[str, int] = {}
    for p in procs:
        a = agg.get(p.service, {})
        ds_last = data[p.dataset]["last_at"] if p.dataset else None
        last_run = max((x for x in (a.get("run", {}).get("last"), a.get("noop", {}).get("last")) if x), default=None)
        last_ok = max((x for x in (last_run, ds_last) if x), default=None)
        last_err = a.get("error", {}).get("last")
        svc = services.get(p.service)
        state, why = proc_state(p, svc, stale=stale, quiet=quiet, last_ok=last_ok,
                                last_err=last_err, last_run=last_run, now=now)
        totals[state] = totals.get(state, 0) + 1
        cats[p.category]["processes"].append({
            "service": p.service, "name": p.name, "does": p.does, "page": p.page, "every_min": p.every_min,
            "state": state, "why": why, "last_ok": _iso(last_ok), "last_error": _iso(last_err),
            "last_stored": _iso(ds_last), "last_message": last_msg.get(p.service),
            "runs_24h": a.get("run", {}).get("n24", 0) + a.get("noop", {}).get("n24", 0),
            "changes_24h": a.get("run", {}).get("n24", 0), "warnings_24h": a.get("warn", {}).get("n24", 0),
            "errors_24h": a.get("error", {}).get("n24", 0),
            "activity": (svc or {}).get("activity"), "since": (svc or {}).get("since"),
            "restarts": (svc or {}).get("restarts"), "mem_mb": (svc or {}).get("mem_mb"), "next_run": (svc or {}).get("next_run"),
        })
    for d in data.values():
        cats[d["category"]]["datasets"].append({**d, "last_at": _iso(d["last_at"])})
    return {"now": _iso(now), "quiet": quiet, "stale": stale, "reported_at": _iso(snap.updated_at) if snap else None,
            "host": payload.get("host", {}), "totals": totals, "categories": [cats[k] for k, _ in CATEGORIES]}


async def events(session: AsyncSession, hours: int = 24, service: str | None = None, category: str | None = None,
                 kinds: set[str] | None = None, limit: int = 300, now: datetime | None = None) -> list[dict]:
    now = now or datetime.utcnow()
    q = select(ProcessEvent).where(ProcessEvent.last_at >= now - timedelta(hours=hours))
    if service:
        q = q.where(ProcessEvent.service == service)
    elif category:
        known = [p.service for p in PROCS]
        mine = [p.service for p in PROCS if p.category == category]
        cond = ProcessEvent.service.in_(mine)
        q = q.where(cond | ProcessEvent.service.notin_(known) if category == "system" else cond)
    if kinds:
        q = q.where(ProcessEvent.kind.in_(kinds))
    rows = (await session.scalars(q.order_by(ProcessEvent.last_at.desc(), ProcessEvent.id.desc()).limit(limit))).all()
    return [{"id": r.id, "service": r.service, "name": BY_SERVICE[r.service].name if r.service in BY_SERVICE else r.service,
             "category": BY_SERVICE[r.service].category if r.service in BY_SERVICE else "system",
             "page": BY_SERVICE[r.service].page if r.service in BY_SERVICE else "Spark",
             "kind": r.kind, "message": r.message, "at": _iso(r.at), "last_at": _iso(r.last_at),
             "count": r.count, "duration_s": r.duration_s} for r in rows]
