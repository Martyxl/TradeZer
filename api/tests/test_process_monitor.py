"""process_monitor: logy služeb → stručné události, bez tajných hodnot."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "data"))
import process_monitor as pm  # noqa: E402


def one(service, *lines):
    return [(e["kind"], e["message"], e["count"]) for e in pm.parse([(service, 1000.0 + i, ln) for i, ln in enumerate(lines)])]


def test_job_results():
    assert one("refresh", 'refresh ok za 15.5s: {"fetched": 210, "new": 0, "skipped": 105, "irrelevant": 63, "predicted": 0}') == [
        ("noop", "staženo 210 · nových 0 · přeskočeno 105 · nerelevantních 63 · predikcí 0", 1)]
    e = pm.parse([("calibrate", 5.0, 'calibrate ok za 2.9s: {"checked": 7, "recorded": 7, "failed": 0}')])[0]
    assert e["kind"] == "run" and e["duration_s"] == 2.9
    assert one("calibrate", "calibrate CHYBA: TimeoutError()") == [("error", "TimeoutError()", 1)]
    # journal ukládá jen prvních 300 znaků → useknutý JSON
    assert one("outlookeval", 'outlook_eval ok za 0.4s: {"created": 2, "tickers": ["XAUUSD", "N')[0][:2] == ("run", "vytvořeno 2")


def test_push_results_and_empty_gamma_is_error():
    assert one("discovery", '  push -> https://tradezer.app/api/discovery/ingest: 200 {"status":"ok","items":95}') == [("run", "položek 95", 1)]
    assert one("portfolio-quotes", '  push OK: {"status":"ok","updated":29}') == [("run", "aktualizováno 29", 1)]
    assert one("gamma", '  push -> https://x/ingest: 200 {"status":"ok","instruments":0}')[0][0] == "error"
    assert one("gamma", '  push -> https://x/ingest: 200 {"status":"ok","instruments":5}')[0][:2] == ("run", "instrumentů 5")
    assert one("discovery", '  push OK: {"status":"error","detail":"chybí items"}')[0][0] == "error"
    assert one("predictor", "Odesláno: {'status': 'ok', 'received': 11, 'saved': 11, 'skipped': 0, 'errors': 0}")[0][0] == "run"


def test_repeats_collapse_and_bulk_lines_merge():
    assert one("predictor", *["Žádné nepredikované zprávy."] * 3) == [("noop", "Žádné nové zprávy k predikci", 3)]
    assert one("valuation-prices", "MU: Yahoo 22 baru -> vlozeno 1, v DB celkem 42", "MRK: Yahoo 22 baru -> vlozeno 0, v DB celkem 9") == [
        ("run", "Denní ceny 2 firem, vloženo 1", 1)]
    assert one("statscompute", "stats:nq ok (5 B, do 2026-11-29)", "orb:nq ok (5 B, do 2026-11-29)") == [("run", "Publikováno 2: stats:nq, orb:nq", 1)]
    assert one("statscollect", "nq: staženo 13415 svíček, nových 200, celkem 21050") == [("run", "Staženy 5m svíčky, nových 200: nq", 1)]


def test_warnings_are_counted_not_errors():
    r = one("smartmoney", *["  fetch fail HTTP Error 404: Not Found"] * 40)
    assert r == [("warn", "fetch fail HTTP Error 404: Not Found", 40)]


def test_systemd_lines():
    assert one("fund", "Started tradezer-fund.service - x.", "tradezer-fund.service: Consumed 5s CPU time.",
               "tradezer-fund.service: Main process exited, code=exited, status=1/FAILURE") == [
        ("start", "Služba spuštěna", 1), ("error", "Proces skončil chybou: Main process exited, code=exited, status=1/FAILURE", 1)]
    assert one("weekend", "Finished tradezer-weekend.service - x.", "Finished tradezer-weekend.service - x.") == [("noop", "Kontrola víkendu", 2)]


def test_no_secrets_or_user_content():
    s = pm.clean("Chyba postgresql://user:tajne@host/db?sslmode=1 token=abc123 key: XYZ jan@novak.cz https://a.cz/x?apikey=1 " + "A" * 40)
    for bad in ("tajne", "abc123", "XYZ", "novak", "apikey=1", "A" * 40):
        assert bad not in s
    # obsah otázek a názvy zpráv do monitoringu nepatří
    assert one("help", "[12] odpovězeno za 2500 ms (300 znaků)") == [("run", "Odpověď na otázku", 1)]
    assert one("predictor", "[14732] Some headline -> ['NQ']") == []


def test_quiet_window_matches_backend():
    from datetime import datetime, timedelta, timezone
    from app.weekend import is_weekend_quiet
    t = datetime(2026, 11, 27, 0, 0, tzinfo=timezone.utc)
    for i in range(0, 7 * 48):
        x = t + timedelta(minutes=30 * i)
        assert pm.is_quiet(x) == is_weekend_quiet(x)


def test_rejected_push_and_scanner_failure_are_errors():
    """Odmítnutý push (gamma 422) a konec scanneru bez dat nesmí z historie zmizet."""
    assert one("gamma", '  push FAIL 422: {"detail":"Prázdný snapshot odmítnut"}') == [
        ("error", 'Odeslání na web selhalo: 422: {"detail":"Prázdný snapshot odmítnut"}', 1)]
    assert one("gamma", "CHYBA: žádný instrument nemá data")[0][:2] == ("error", "žádný instrument nemá data")
