from __future__ import annotations

import csv
import json

from tools import hybrid_report as hr

COLS = ["event", "ts_utc", "signal_id", "channel", "tp_index", "ticket", "magic", "symbol", "direction",
        "req_entry", "req_sl", "req_tp", "volume", "fill", "close_price", "close_reason", "realized_profit"]


def _leg(sid, ticket, tp_index, fill, close, reason, profit, direction="BUY", sl=3882.0, vol=0.2, ch="HG"):
    base = {"signal_id": sid, "channel": ch, "tp_index": tp_index, "ticket": ticket, "magic": 15000 + tp_index,
            "symbol": "XAUUSD", "direction": direction, "req_entry": 3892.0, "req_sl": sl, "req_tp": 0,
            "volume": vol, "fill": fill}
    return [{**base, "event": "OPEN", "ts_utc": "2026-11-02T08:19:01Z"},
            {**base, "event": "CLOSE", "ts_utc": "2026-11-02T13:30:39Z", "close_price": close,
             "close_reason": reason, "realized_profit": profit}]


def _write(tmp_path, rows):
    p = tmp_path / "trades.csv"
    with p.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS)
        w.writeheader()
        w.writerows(rows)
    return p


def test_r_ours_vs_provider(tmp_path):
    # TP1 a +1R, TP2 a +2R su 0.2+0.2 lotti, rischio 10$ x 0.2 x 100 = 200 a gamba
    rows = _leg("a1", 1, 1, 3892, 3902, "TP", 200) + _leg("a1", 2, 2, 3892, 3912, "TP", 400)
    # stop pieno prima del TP
    rows += _leg("b2", 3, 1, 3892, 3882, "SL", -200) + _leg("b2", 4, 2, 3892, 3882, "SL", -200)
    # chiusura anticipata a -0,5R
    rows += _leg("c3", 5, 1, 3892, 3887, "UNKNOWN", -100)
    rows += [{**r, "ts_utc": "2026-11-05T10:00:00Z"} for r in _leg("x9", 6, 1, 1.1, 1.2, "TP", 9, ch="IT")]
    events = tmp_path / "ev.jsonl"
    events.write_text(json.dumps({"signal_id": "a1", "message_id": 7094}) + "\n", encoding="utf-8")
    provider = tmp_path / "prov.json"
    provider.write_text(json.dumps([
        {"id": "p1", "symbol": "XAUUSD", "direction": "BUY", "category": "Gold", "status": "win",
         "opened_at": "2026-11-01T00:00:00+00:00", "result_rr": 4.32,
         "telegram_message_id": "tg:-1001969939917:7094"},
        {"id": "p2", "symbol": "XAUUSD", "direction": "BUY", "category": "Gold", "status": "loss",
         "opened_at": "2026-11-02T08:30:00+00:00", "result_rr": -0.5, "telegram_message_id": None},
        {"id": "p3", "symbol": "US500", "direction": "BUY", "category": "Indici",
         "opened_at": "2026-11-02T08:30:00+00:00", "result_rr": 1.4},
    ]), encoding="utf-8")
    out = tmp_path / "out"
    assert hr.main(["--journal", str(_write(tmp_path, rows)), "--events", str(events),
                    "--provider", str(provider), "--out", str(out)]) == 0
    setups = {r["signal_id"]: r for r in csv.DictReader((out / "hybrid_setups.csv").open(encoding="utf-8"))}
    assert set(setups) == {"a1", "b2", "c3"}
    assert (float(setups["a1"]["r_ours"]), float(setups["a1"]["r_provider"]), setups["a1"]["best_tp"]) == (1.5, 4.32, "2")
    assert float(setups["b2"]["r_ours"]) == -1.0 and float(setups["b2"]["r_provider"]) == -0.5
    assert float(setups["c3"]["r_ours"]) == -0.5 and setups["c3"]["r_provider"] == ""
    (m,) = list(csv.DictReader((out / "hybrid_months.csv").open(encoding="utf-8")))
    assert (m["month"], m["setups"], float(m["r_ours"]), m["provider_setups"], float(m["r_provider_all"])) == (
        "2026-11", "3", 0.0, "2", 3.82)
    assert "| 2026-11 | CH_HYBRIDGOLD | 3 |" in (out / "hybrid_report.md").read_text(encoding="utf-8")
