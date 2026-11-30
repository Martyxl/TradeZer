#!/usr/bin/env python3
"""Hlášení procesů ze Sparku do Admin → Monitoring (POST /api/monitor/ingest).

Čte jen stav systemd služeb `tradezer-*` a jejich journal (od posledního kurzoru), nic nespouští ani nemění.
Z logů posílá stručné události (co doběhlo, kolik se uložilo, chyby), ne celé logy; tajné hodnoty a e-maily maže.

  python3 process_monitor.py --dry-run     → vypíše hlášení, nic neposílá a neposouvá kurzor
  python3 process_monitor.py --loop 120    → smyčka (systemd: scripts/spark/install_monitor.sh)

O víkendovém útlumu (pá 17:30 – ne 16:00 ET, viz api/app/weekend.py) hlásí jen jednou za hodinu, ať Neon spí.
Env: TRADEZER_TOKEN (scans.env), volitelně TRADEZER_API.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("TRADEZER_API", "https://tradezer.app")
CURSOR_FILE = os.path.expanduser("~/tradezer/.monitor_cursor")
PREFIX = "tradezer-"
MAX_EVENTS = 400
QUIET_EVERY_S = 3600
BUSY_CPU = 0.05          # podíl jádra během měření
BUSY_LINE_S = 25         # služba právě něco vypsala a ještě nehlásila výsledek
CPU_SAMPLE_S = 2.0
UA = "TradezerMonitor/1.0"
BULK_GAP_S = {"edge": 60}      # větší pauza mezi řádky = nový běh (jinak 30 min)

# co znamená změnu (jinak je běh „prázdný")
CHANGED = ("new", "predicted", "recorded", "saved", "updated", "created", "items", "instruments", "insiders", "funds",
           "stakes", "positions", "trades", "inserted")
ZERO_IS_ERROR = {"gamma": "Nestažen žádný instrument (zdroj opcí nedostupný)"}
CZ = {"fetched": "staženo", "new": "nových", "skipped": "přeskočeno", "irrelevant": "nerelevantních", "predicted": "predikcí",
      "checked": "zkontrolováno", "recorded": "uloženo", "failed": "chyb", "errors": "chyb", "created": "vytvořeno",
      "updated": "aktualizováno", "items": "položek", "instruments": "instrumentů", "insiders": "insiderů", "funds": "fondů",
      "stakes": "podílů", "positions": "pozic", "trades": "obchodů", "received": "přijato", "saved": "uloženo",
      "unresolvable": "neměřitelných", "inserted": "vloženo", "state": "stav"}
HIDE = {"status", "tickers"}

_SECRET = re.compile(r"(?i)\b(token|key|apikey|api_key|password|passwd|secret|authorization|bearer)\b(\s*[=:]\s*|\s+)[^\s,;&]+")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_URLQ = re.compile(r"(https?://[^\s?]+)\?\S*")
_USERINFO = re.compile(r"\b([a-z][a-z0-9+]*://)[^\s/@]+@")
_LONG = re.compile(r"\b[A-Za-z0-9_\-]{32,}\b")


def clean(s: str, n: int = 280) -> str:
    """Bez tajných hodnot, e-mailů a parametrů URL; zkráceno."""
    s = re.sub(r"\x1b\[[0-9;]*m", "", s)
    s = _USERINFO.sub(r"\1***@", s)
    s = _URLQ.sub(r"\1", s)
    s = _SECRET.sub(r"\1 ***", s)
    s = _EMAIL.sub("***", s)
    s = _LONG.sub("***", s)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _dict(text: str) -> dict | None:
    for load in (json.loads, ast.literal_eval):
        try:
            d = load(text)
            return d if isinstance(d, dict) else None
        except (ValueError, SyntaxError):
            continue
    # zkrácený JSON z logu (journal ukládá jen začátek) → aspoň číselné dvojice
    pairs = re.findall(r"[\"'](\w+)[\"']:\s*(-?\d+)", text)
    return {k: int(v) for k, v in pairs} or None


def describe(d: dict) -> str:
    return " · ".join(f"{CZ.get(k, k)} {v}" for k, v in d.items() if k not in HIDE and isinstance(v, (int, float, str)))


def result_event(service: str, d: dict, label: str = "") -> tuple[str, str]:
    text = describe(d) or "hotovo"
    msg = f"{label}: {text}" if label else text
    if d.get("status") not in (None, "ok"):
        return "error", f"Server odmítl data: {d.get('detail') or d.get('status')}"
    nums = [d[k] for k in CHANGED if isinstance(d.get(k), (int, float))]
    if service in ZERO_IS_ERROR and not any(nums):
        return "error", ZERO_IS_ERROR[service]
    if any(isinstance(d.get(k), int) and d[k] > 0 for k in ("failed", "errors")) and not any(nums):
        return "error", msg
    return ("run" if any(nums) or not nums else "noop"), msg


class Parser:
    """Řádky logů jedné služby → události. Hromadné řádky (firmy, instrumenty) se slučují do jedné."""

    def __init__(self, service: str):
        self.s = service
        self.out: list[dict] = []
        self.bulk: dict[str, dict] = {}
        self.warns: dict[str, dict] = {}

    def add(self, kind: str, message: str, at: float, duration: float | None = None) -> None:
        self.out.append({"service": self.s, "kind": kind, "message": clean(message) or kind, "at": at, "count": 1, "duration_s": duration})

    def _bulk(self, key: str, at: float, item: str, n: int = 0) -> None:
        b = self.bulk.setdefault(key, {"at": at, "items": [], "n": 0})
        if at - b["at"] > BULK_GAP_S.get(key, 1800):      # další běh, ne pokračování
            self._flush(key)
            b = self.bulk.setdefault(key, {"at": at, "items": [], "n": 0})
        b["at"] = at
        b["n"] += n
        if item not in b["items"]:
            b["items"].append(item)

    def _flush(self, key: str) -> None:
        b = self.bulk.pop(key)
        items, n = b["items"], b["n"]
        short = ", ".join(items[:12]) + (f" a další {len(items) - 12}" if len(items) > 12 else "")
        if key == "candles":
            self.add("run" if n else "noop", f"Staženy 5m svíčky, nových {n}: {short}", b["at"])
        elif key == "prices":
            self.add("run" if n else "noop", f"Denní ceny {len(items)} firem, vloženo {n}", b["at"])
        elif key == "publish":
            self.add("run", f"Publikováno {len(items)}: {short}", b["at"])
        elif key == "season":
            self.add("run", f"Sezónnost přepočtena: {short}", b["at"])
        elif key == "edge":
            self.add("noop", f"Přepočet dnešního dne: {', '.join(sorted(items))}", b["at"])

    def line(self, at: float, text: str) -> None:
        t = text.strip()
        s = self.s
        if not t:
            return
        t = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[\w+ *\] ?", lambda m: "[error] " if "error" in m.group() else "", t)      # hlavička structlogu
        # systemd
        if m := re.match(r"(Started|Stopped|Finished|Failed to start) tradezer-", t):
            k = m.group(1)
            if s == "weekend":
                if k == "Finished":
                    self.add("noop", "Kontrola víkendu", at)
                return
            if k == "Finished":
                self.add("run", "Běh dokončen", at)
            else:
                self.add({"Started": "start", "Stopped": "stop"}.get(k, "error"),
                         {"Started": "Služba spuštěna", "Stopped": "Služba zastavena"}.get(k, "Službu se nepodařilo spustit"), at)
            return
        if re.search(r"Main process exited, code=(exited, status=[1-9]|killed|dumped)|Failed with result", t):
            self.add("error", "Proces skončil chybou: " + t.split(": ", 1)[-1], at)
            return
        if re.search(r"Consumed .* CPU time|^(Starting|Stopping) |DeprecationWarning|^\s*now = ", t):
            return
        # výsledky úloh
        if m := re.match(r"\w+ ok za ([\d.]+)s: (\{.*)", t):
            d = _dict(m.group(2))
            if d:
                kind, msg = result_event(s, d, "Víkendový průchod zpráv" if s == "weekend" else "")
                self.add(kind, msg, at, float(m.group(1)))
            return
        if m := re.match(r"(\w+ )?CHYBA: (.*)", t):
            self.add("error", m.group(2), at)
            return
        if m := re.search(r"push (?:->|OK)\D*.*?(\{.*)", t):
            d = _dict(m.group(1))
            if d and s not in ("regime", "fund"):      # tam je výmluvnější vlastní řádek níž
                self.add(*result_event(s, d), at)
            return
        if m := re.match(r"push (HTTP|fail|selhal)(.*)", t, re.I):
            self.add("error", "Odeslání na web selhalo:" + m.group(2), at)
            return
        if m := re.match(r"Odesláno: (\{.*)", t):
            d = _dict(m.group(1))
            if d:
                self.add(*result_event(s, d), at)
            return
        if "Žádné nepredikované" in t:
            self.add("noop", "Žádné nové zprávy k predikci", at)
            return
        if m := re.match(r"(\w+): staženo \d+ svíček, nových (\d+)", t):
            self._bulk("candles", at, m.group(1), int(m.group(2)))
            return
        if m := re.match(r"([\w.^=-]+): Yahoo \d+ baru -> vlozeno (\d+)", t):
            self._bulk("prices", at, m.group(1), int(m.group(2)))
            return
        if m := re.match(r"((?:stats|orb|live):\w+) ok", t):
            self._bulk("publish", at, m.group(1))
            return
        if m := re.match(r"sezónnost (\w+): \d+ dní", t):
            self._bulk("season", at, m.group(1))
            return
        if s == "edge-live" and (m := re.match(r"\d\d:\d\d (\w+): ", t)):
            self._bulk("edge", at, m.group(1))
            return
        if m := re.search(r"upcoming (\d+) firem, (\d+) upozornění", t):
            self.add("run" if m.group(2) != "0" else "noop", f"Kalendář výsledků: {m.group(1)} firem, upozornění {m.group(2)}", at)
            return
        if s == "regime" and (m := re.search(r"režim: ([^|]+)\|", t)):
            self.add("run", f"Režim trhu: {m.group(1).strip()}", at)
            return
        if s == "fund" and (m := re.match(r"(?:přecenění: )?equity (.*)", t)):
            self.add("run", "Hodnota fondu " + m.group(1), at)
            return
        if s == "warm" and re.search(r"\b200 \d+ms\b", t):
            bad = [x for x in re.findall(r"(\S+) (\d{3}) \d+ms", t) if x[1] != "200"]
            self.add("warn" if bad else "noop", "Stránka neodpověděla správně: " + ", ".join(b[0] for b in bad) if bad else "Cache zahřátá", at)
            return
        if s == "weekend" and (m := re.search(r"((?:začátek|konec) víkendu.*)", t)):
            self.add("run", m.group(1), at)
            return
        if s == "vision" and (m := re.match(r"\[job (\d+)\] (OK|FAIL)(.*)", t)):
            self.add("run" if m.group(2) == "OK" else "error", f"Screenshot {m.group(1)}: " + ("přečten" if m.group(2) == "OK" else m.group(3)), at)
            return
        if s == "help" and (m := re.match(r"\[\d+\] odpovězeno za (\d+) ms", t)):
            self.add("run", "Odpověď na otázku", at, int(m.group(1)) / 1000)
            return
        # varování: opakované stejné hlášky se sčítají
        if re.search(r"fetch fail|HTTP Error \d|nedostupný|\bchybí\b|timed? ?out|FINRA fail", t, re.I):
            w = self.warns.setdefault(re.sub(r"^\S+: ", "", t), {"at": at, "n": 0})
            w["at"], w["n"] = at, w["n"] + 1
            return
        if re.search(r"Traceback \(most recent|\bselhal|\bchyba\b|[A-Z]\w*(Error|Exception)\b|\[error", t):
            self.add("error", t, at)

    def finish(self) -> list[dict]:
        for k in list(self.bulk):
            self._flush(k)
        for text, w in self.warns.items():
            self.out.append({"service": self.s, "kind": "warn", "message": clean(text), "at": w["at"], "count": w["n"], "duration_s": None})
        return sorted(self.out, key=lambda e: e["at"])


def parse(rows: list[tuple[str, float, str]]) -> list[dict]:
    """[(služba, čas, řádek)] → události. `noop` a `warn` se slučují i uvnitř dávky."""
    by: dict[str, Parser] = {}
    for service, at, text in rows:
        by.setdefault(service, Parser(service)).line(at, text)
    out: list[dict] = []
    for p in by.values():
        prev = None
        for e in p.finish():
            if prev and prev["kind"] == e["kind"] and e["kind"] in ("noop", "warn", "error") and prev["message"] == e["message"]:
                prev["count"] += e["count"]
                prev["at"] = e["at"]
                continue
            out.append(e)
            prev = e
    return sorted(out, key=lambda e: e["at"])


# ── sběr ─────────────────────────────────────────────────────────────────────
def sh(*cmd: str, timeout: int = 60) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace").stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def units() -> list[str]:
    out = sh("systemctl", "--user", "list-unit-files", f"{PREFIX}*.service", "--no-legend", "--plain", "--no-pager")
    return [ln.split()[0] for ln in out.splitlines() if ln.split()]


PROPS = "Id,ActiveState,SubState,Result,NRestarts,MemoryCurrent,CPUUsageNSec,ActiveEnterTimestamp,TriggeredBy"


def show(names: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for block in sh("systemctl", "--user", "show", "-p", PROPS, "--timestamp=unix", *names).split("\n\n"):
        d = dict(ln.split("=", 1) for ln in block.splitlines() if "=" in ln)
        if d.get("Id"):
            out[d["Id"]] = d
    return out


def _int(v: str | None) -> int | None:
    v = (v or "").lstrip("@")
    return int(v) if v.isdigit() and len(v) < 19 else None


def next_runs() -> dict[str, float]:
    out = {}
    for t in sh("systemctl", "--user", "list-timers", f"{PREFIX}*", "--all", "--output=json").splitlines():
        try:
            for x in json.loads(t):
                if x.get("next"):
                    out[x["activates"]] = x["next"] / 1e6
        except (ValueError, KeyError, TypeError):
            pass
    return out


def services(last_lines: dict[str, tuple[float, str, bool]]) -> list[dict]:
    names = units()
    if not names:
        return []
    a = show(names)
    time.sleep(CPU_SAMPLE_S)
    b = show(names)
    nxt, now, out = next_runs(), time.time(), []
    for name in names:
        d = b.get(name, {})
        service = name[len(PREFIX):].removesuffix(".service")
        cpu = ((_int(d.get("CPUUsageNSec")) or 0) - (_int(a.get(name, {}).get("CPUUsageNSec")) or 0)) / 1e9 / CPU_SAMPLE_S
        at, text, final = last_lines.get(service, (0.0, "", True))
        active = d.get("ActiveState", "unknown")
        busy = active in ("active", "activating") and service != "monitor" and (
            cpu > BUSY_CPU or active == "activating" or (now - at < BUSY_LINE_S and not final))
        mem, since = _int(d.get("MemoryCurrent")), _int(d.get("ActiveEnterTimestamp"))
        out.append({
            "service": service, "active": active, "sub": d.get("SubState"), "result": d.get("Result"),
            "scheduled": bool(d.get("TriggeredBy")), "busy": busy, "activity": clean(text, 190) if busy and text else None,
            "since": iso(since) if since else None, "next_run": iso(nxt[name]) if name in nxt else None,
            "restarts": _int(d.get("NRestarts")), "mem_mb": round(mem / 1048576, 1) if mem else None,
        })
    return out


def host() -> dict:
    h: dict = {"models": []}
    try:
        h["load"] = round(os.getloadavg()[0], 2)
        mem = dict(re.findall(r"(\w+):\s+(\d+) kB", open("/proc/meminfo", encoding="ascii").read()))
        h["mem_used_pct"] = round(100 * (1 - int(mem["MemAvailable"]) / int(mem["MemTotal"])), 1)
        du = shutil.disk_usage(os.path.expanduser("~"))
        h["disk_used_pct"] = round(100 * du.used / du.total, 1)
    except (OSError, KeyError, ValueError):
        pass
    gpu = sh("nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits", timeout=10).strip().splitlines()
    if gpu and gpu[0].strip().isdigit():
        h["gpu_pct"] = float(gpu[0])
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/ps", timeout=5) as r:
            h["models"] = [str(m.get("name", ""))[:80] for m in json.load(r).get("models", [])][:10]
    except (OSError, ValueError):
        pass
    return h


def journal(cursor: str | None) -> tuple[list[tuple[str, float, str]], str | None]:
    cmd = ["journalctl", "--user", "-u", f"{PREFIX}*", "-o", "json", "--no-pager"]
    cmd += ["--after-cursor", cursor] if cursor else ["--since", "-24h"]
    rows, last = [], cursor
    for ln in sh(*cmd, timeout=180).splitlines():
        try:
            j = json.loads(ln)
        except ValueError:
            continue
        last = j.get("__CURSOR", last)
        unit = j.get("_SYSTEMD_USER_UNIT") or ""
        if not unit.startswith(PREFIX):
            unit = j.get("USER_UNIT") or j.get("UNIT") or ""
        msg = j.get("MESSAGE")
        if not unit.startswith(PREFIX) or not isinstance(msg, str):
            continue
        rows.append((unit[len(PREFIX):].removesuffix(".service"), int(j["__REALTIME_TIMESTAMP"]) / 1e6, msg))
    return rows, last


def read_cursor() -> str | None:
    try:
        return open(CURSOR_FILE, encoding="utf8").read().strip() or None
    except OSError:
        return None


def post(body: dict) -> dict:
    req = urllib.request.Request(f"{API}/api/monitor/ingest", data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "X-Internal-Token": os.environ["TRADEZER_TOKEN"], "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


def build() -> tuple[dict, list[dict], str | None]:
    rows, cursor = journal(read_cursor())
    last_lines: dict[str, tuple[float, str, bool]] = {}
    for service, at, text in rows:
        p = Parser(service)
        p.line(at, text)
        last_lines[service] = (at, text, any(e["kind"] in ("run", "noop", "stop") for e in p.finish()))
    events = parse(rows)
    for e in events:
        e["at"] = iso(e["at"])
    return {"host": host(), "services": services(last_lines)}, events, cursor


def once(dry: bool) -> None:
    snap, events, cursor = build()
    if dry:
        print(json.dumps({**snap, "events": events}, ensure_ascii=False, indent=1))
        return
    chunks = [events[i:i + MAX_EVENTS] for i in range(0, len(events), MAX_EVENTS)] or [[]]
    for c in chunks:
        res = post({**snap, "events": c})
    if cursor:                       # kurzor až po úspěšném odeslání
        with open(CURSOR_FILE, "w", encoding="utf8") as f:
            f.write(cursor)
    print(f"odesláno: služeb {len(snap['services'])}, událostí {len(events)}, {res}", flush=True)


def is_quiet(now: datetime | None = None) -> bool:
    t = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
    hm, dow = t.hour * 100 + t.minute, t.isoweekday()
    return (dow == 5 and hm >= 1730) or dow == 6 or (dow == 7 and hm < 1600)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", type=float, default=0, help="opakuj po N sekundách")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if not a.dry_run and not os.environ.get("TRADEZER_TOKEN"):
        sys.exit("chybí TRADEZER_TOKEN")
    if not a.loop:
        once(a.dry_run)
        return
    last_sent = 0.0
    while True:
        if not is_quiet() or time.time() - last_sent >= QUIET_EVERY_S:
            try:
                once(a.dry_run)
            except (OSError, ValueError, urllib.error.URLError) as e:
                print(f"hlášení neodešlo: {clean(repr(e), 160)}", flush=True)
            last_sent = time.time()
        time.sleep(a.loop)


if __name__ == "__main__":
    main()
