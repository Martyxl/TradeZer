"""Hledání firem pro přidání do Valuation Radaru (našeptávač).

Zdroj: seznam SEC `company_tickers_exchange.json` (ticker, název, burza) — stejné pokrytí, ze kterého
počítáme výkazy. Hledání je tolerantní k mezerám, pomlčkám, diakritice a velikosti písmen
(„Cocacola“, „Pepsi Co“, „coca-cola“ → KO/PEP). Firmy, které u SEC nevykazují (např. Nestlé), tu nejsou.
"""
from __future__ import annotations

import json
import re
import time
import unicodedata
import urllib.request
from dataclasses import dataclass

import structlog

from app.config import settings

log = structlog.get_logger(__name__)

SEC_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
CACHE_S = 86_400
LIMIT = 8

# body skóre (vyšší = lepší shoda)
S_TICKER, S_TICKER_PREFIX, S_NAME_PREFIX, S_WORD_PREFIX, S_NAME_CONTAINS = 1000, 600, 500, 400, 300
P_OTC, P_NO_EXCHANGE, B_IN_RADAR = 150, 100, 50
MIN_CONTAINS = 3          # kratší dotaz hledá jen od začátku slov
# běžné názvy, pod kterými firmu SEC nevede (značka ≠ právní název)
ALIASES = {"google": "GOOGL", "facebook": "META", "tsmc": "TSM", "jnj": "JNJ", "berkshirehathaway": "BRK-B"}

_SUFFIX = {"INC": "Inc.", "CO": "Co.", "CORP": "Corp.", "CORPORATION": "Corporation", "LTD": "Ltd.", "PLC": "plc",
           "LLC": "LLC", "LP": "LP", "SA": "SA", "AG": "AG", "NV": "NV", "SE": "SE", "AB": "AB", "ASA": "ASA",
           "HOLDINGS": "Holdings", "GROUP": "Group", "COMPANY": "Company", "THE": "The", "DE": "de", "CV": "CV", "SAB": "SAB"}


@dataclass(frozen=True)
class Company:
    cik: int
    ticker: str
    name: str
    exchange: str | None
    compact: str          # název bez mezer a interpunkce, malými písmeny, bez diakritiky
    words: tuple[str, ...]


def fold(s: str) -> str:
    """Malá písmena bez diakritiky; „Nestlé“ → „nestle“."""
    return "".join(c for c in unicodedata.normalize("NFKD", s.lower()) if not unicodedata.combining(c))


def compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", fold(s))


def pretty(name: str, ticker: str = "") -> str:
    """SEC píše některé názvy velkými písmeny („COCA COLA CO“) → „Coca Cola Co.“. Smíšené názvy nechá."""
    if name != name.upper():
        return name
    out = []
    for w in name.split():
        key = w.strip(".,")
        if key == ticker:
            out.append(w)                                  # ASML, SAP
        elif key in _SUFFIX:
            out.append(_SUFFIX[key])
        elif re.search(r"[&\d]", w) or (len(key) <= 3 and not re.search(r"[AEIOUY]", key)):
            out.append(w)                                  # AT&T, 3M, IBM zůstanou
        else:
            out.append(w.capitalize())
    return " ".join(out)


def parse(raw: dict) -> list[Company]:
    fields = raw.get("fields") or []
    idx = {f: i for i, f in enumerate(fields)}
    out = []
    for row in raw.get("data") or []:
        try:
            ticker = str(row[idx["ticker"]]).upper().strip()
            name = str(row[idx["name"]]).strip()
            cik = int(row[idx["cik"]])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if not ticker or not name:
            continue
        exch = row[idx["exchange"]] if "exchange" in idx else None
        out.append(Company(cik, ticker, name, exch, compact(name), tuple(re.findall(r"[a-z0-9]+", fold(name)))))
    return out


_cache: dict = {"data": None, "ts": 0.0}


def load() -> list[Company]:
    """Seznam firem SEC (cache 24 h, při výpadku poslední známý). Blokující — volat přes threadpool."""
    now = time.time()
    if _cache["data"] and now - _cache["ts"] < CACHE_S:
        return _cache["data"]
    try:
        req = urllib.request.Request(SEC_URL, headers={"User-Agent": settings.sec_user_agent})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = parse(json.loads(r.read().decode()))
        if data:
            _cache.update(data=data, ts=now)
            return data
    except Exception as e:  # noqa: BLE001
        log.warning("SEC company list fetch fail", error=str(e))
    return _cache["data"] or []


def _score(c: Company, q_ticker: str, q_compact: str, q_words: list[str]) -> int:
    if c.ticker == q_ticker:
        return S_TICKER
    s = 0
    if q_ticker and len(q_ticker) <= 6 and c.ticker.startswith(q_ticker):
        s = S_TICKER_PREFIX - (len(c.ticker) - len(q_ticker))
    if q_compact and c.compact.startswith(q_compact):
        s = max(s, S_NAME_PREFIX)
    elif q_words and all(any(w.startswith(q) for w in c.words) for q in q_words):
        s = max(s, S_WORD_PREFIX)
    elif len(q_compact) >= MIN_CONTAINS and q_compact in c.compact:
        s = max(s, S_NAME_CONTAINS)
    return s


def search(companies: list[Company], query: str, radar: set[str] | frozenset[str] = frozenset(), limit: int = LIMIT) -> list[dict]:
    """Nejlepší shody; jedna firma (CIK) = jeden řádek s hlavním tickerem, kromě přesné shody tickeru."""
    q = query.strip()
    if not q:
        return []
    q_ticker = re.sub(r"\s+", "", q.upper())
    q_compact = compact(q)
    q_words = re.findall(r"[a-z0-9]+", fold(q))
    alias = ALIASES.get(q_compact)
    best: dict[int, tuple[int, Company]] = {}
    for c in companies:
        s = S_TICKER if c.ticker == alias else _score(c, q_ticker, q_compact, q_words)
        if not s:
            continue
        if s < S_TICKER:
            s -= P_OTC if c.exchange == "OTC" else P_NO_EXCHANGE if not c.exchange else 0
            s -= 40 if "-" in c.ticker else 0                       # prioritní akcie / warranty (KO-PB…)
        s += B_IN_RADAR if c.ticker in radar else 0
        cur = best.get(c.cik)
        if cur is None or (s, -len(c.ticker)) > (cur[0], -len(cur[1].ticker)):
            best[c.cik] = (s, c)
    ranked = sorted(best.values(), key=lambda x: (-x[0], len(x[1].name), x[1].ticker))[:limit]
    return [{"ticker": c.ticker, "name": pretty(c.name, c.ticker), "exchange": c.exchange} for _, c in ranked]


def find_exact(companies: list[Company], ticker: str) -> Company | None:
    t = ticker.strip().upper()
    return next((c for c in companies if c.ticker == t), None)
