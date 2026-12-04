"""Report Hybrid in R: nostro R per setup accanto all'R pubblicato dal provider.

R nostro = P/L del setup / rischio reale, con rischio reale = somma sulle gambe di
volume x |fill - SL iniziale| x valore del punto (ricavato dalla gamba stessa:
profitto / movimento). Il provider conta un setup come una posizione virtuale al
miglior TP raggiunto: il confronto mese per mese mostra quanto perdiamo per
split, slippage e gestione.

Input (solo lettura, file copiati dalla VPS):
  --journal  journal EA (trades_YYYYMM.csv: righe OPEN/CLOSE per gamba)
  --events   bridge_events.jsonl (signal_id -> message_id del setup)
  --provider export JSON della tabella ``signals`` della piattaforma risultati

  python tools/hybrid_report.py --journal trades_nov.csv --events events.jsonl \\
      --provider provider_signals.json --out C:\\agent_out\\hybrid
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

HYBRID_TAGS = {"HG": "CH_HYBRIDGOLD", "HF": "CH_HYBRIDFX"}
HYBRID_CHATS = {"CH_HYBRIDGOLD": -1001969939917, "CH_HYBRIDFX": -1002088387580}
PROVIDER_CATEGORY = {"CH_HYBRIDGOLD": "Gold", "CH_HYBRIDFX": "Forex"}
MATCH_WINDOW = timedelta(hours=2)


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _f(s: str | None) -> float:
    try:
        return float(s) if s not in (None, "") else 0.0
    except ValueError:
        return 0.0


@dataclass
class Setup:
    signal_id: str
    channel: str
    symbol: str
    direction: str
    opened: datetime
    entry: float
    sl: float
    legs: list[dict] = field(default_factory=list)
    message_id: int | None = None
    provider_r: float | None = None
    provider_status: str = ""

    @property
    def closed(self) -> list[dict]:
        return [g for g in self.legs if g.get("close_price")]

    @property
    def pnl(self) -> float:
        return sum(_f(g["realized_profit"]) for g in self.closed)

    def _sign(self) -> int:
        return 1 if self.direction == "BUY" else -1

    def risk_ccy(self) -> float:
        """Rischio reale in valuta conto: volume x distanza fill-SL x valore punto."""
        values = []
        for g in self.closed:
            dist = abs(_f(g["fill"]) - _f(g["req_sl"] or self.sl))
            move = (_f(g["close_price"]) - _f(g["fill"])) * self._sign()
            # Gambe chiuse quasi al fill: swap/commissioni falserebbero il valore del punto.
            if dist > 0 and abs(move) >= 0.25 * dist and _f(g["volume"]) > 0:
                values.append(_f(g["realized_profit"]) / (move * _f(g["volume"])))
        if not values:
            return 0.0
        per_unit = statistics.median(values)
        return sum(_f(g["volume"]) * abs(_f(g["fill"]) - _f(g["req_sl"] or self.sl)) * per_unit
                   for g in self.legs)

    def r_price(self) -> float | None:
        """R senza valuta: somma vol x movimento / somma vol x distanza SL."""
        den = sum(_f(g["volume"]) * abs(_f(g["fill"]) - _f(g["req_sl"] or self.sl)) for g in self.closed)
        if den <= 0:
            return None
        num = sum(_f(g["volume"]) * (_f(g["close_price"]) - _f(g["fill"])) * self._sign() for g in self.closed)
        return num / den

    def r_ours(self) -> float | None:
        risk = self.risk_ccy()
        return self.pnl / risk if risk > 0 else self.r_price()

    @property
    def best_tp(self) -> int:
        return max((int(g["tp_index"]) for g in self.closed if g.get("close_reason") == "TP"), default=0)


def load_journal(paths: list[Path]) -> dict[str, Setup]:
    setups: dict[str, Setup] = {}
    legs: dict[str, dict] = {}
    for p in paths:
        with p.open(encoding="utf-8-sig", newline="") as fh:
            for r in csv.DictReader(fh):
                ch = HYBRID_TAGS.get(r.get("channel", ""))
                if not ch or r.get("event") not in ("OPEN", "CLOSE") or not r.get("signal_id"):
                    continue
                leg = legs.setdefault(r["ticket"], {})
                # Le righe CLOSE dopo un riavvio EA hanno req_* a zero: tieni quelli dell'OPEN.
                leg.update({k: v for k, v in r.items()
                            if v not in (None, "") and not (k.startswith("req_") and not _f(v))})
                sid = r["signal_id"]
                if sid not in setups:
                    setups[sid] = Setup(sid, ch, r["symbol"], r["direction"], _ts(r["ts_utc"]),
                                        _f(r["req_entry"]), _f(r["req_sl"]))
                s = setups[sid]
                if all(g is not leg for g in s.legs):
                    s.legs.append(leg)
                s.opened = min(s.opened, _ts(r["ts_utc"]))
    return setups


def attach_message_ids(setups: dict[str, Setup], events: Path | None) -> None:
    if not events or not events.exists():
        return
    for line in events.open(encoding="utf-8-sig"):
        line = line.strip().lstrip("\ufeff")
        if not line:
            continue
        e = json.loads(line)
        s = setups.get(e.get("signal_id") or "")
        if s and s.message_id is None and e.get("message_id") is not None:
            s.message_id = int(e["message_id"])


def attach_provider(setups: dict[str, Setup], rows: list[dict]) -> list[dict]:
    """Associa i setup del provider: prima per message_id Telegram, poi simbolo/direzione/orario."""
    by_msg = {r["telegram_message_id"]: r for r in rows if r.get("telegram_message_id")}
    used: set[str] = set()
    for s in sorted(setups.values(), key=lambda x: x.opened):
        row = by_msg.get(f"tg:{HYBRID_CHATS[s.channel]}:{s.message_id}") if s.message_id else None
        if row is None:
            cands = [r for r in rows if r["id"] not in used and r.get("opened_at")
                     and r.get("symbol") == s.symbol and r.get("direction") == s.direction
                     and abs(_ts(r["opened_at"]) - s.opened) <= MATCH_WINDOW]
            row = min(cands, key=lambda r: abs(_ts(r["opened_at"]) - s.opened), default=None)
        if row is not None and row["id"] not in used:
            used.add(row["id"])
            s.provider_r = row.get("result_rr")
            s.provider_status = row.get("status") or ""
    return [r for r in rows if r["id"] not in used]


def monthly(setups: dict[str, Setup], provider: list[dict]) -> list[dict]:
    out: dict[tuple[str, str], dict] = defaultdict(lambda: {
        "setups": 0, "pnl": 0.0, "r_ours": 0.0, "matched": 0, "r_provider_matched": 0.0,
        "provider_setups": 0, "r_provider_all": 0.0})
    for s in setups.values():
        m = out[(s.opened.strftime("%Y-%m"), s.channel)]
        m["setups"] += 1
        m["pnl"] += s.pnl
        m["r_ours"] += s.r_ours() or 0.0
        if s.provider_r is not None:
            m["matched"] += 1
            m["r_provider_matched"] += s.provider_r
    cat = {v: k for k, v in PROVIDER_CATEGORY.items()}
    ours = {k[0] for k in out}
    for r in provider:
        ch = cat.get(r.get("category") or "")
        if ch and r.get("opened_at") and r["opened_at"][:7] in ours:
            m = out[(r["opened_at"][:7], ch)]
            m["provider_setups"] += 1
            m["r_provider_all"] += r.get("result_rr") or 0.0
    return [{"month": k[0], "channel": k[1], **{f: round(x, 2) for f, x in v.items()}}
            for k, v in sorted(out.items())]


def setup_rows(setups: dict[str, Setup]) -> list[dict]:
    rows = []
    for s in sorted(setups.values(), key=lambda x: x.opened):
        r = s.r_ours()
        rows.append({
            "opened_utc": s.opened.strftime("%Y-%m-%d %H:%M"), "channel": s.channel,
            "symbol": s.symbol, "direction": s.direction, "entry": s.entry, "sl": s.sl,
            "legs": len(s.legs), "best_tp": s.best_tp, "pnl": round(s.pnl, 2),
            "risk": round(s.risk_ccy(), 2), "r_ours": None if r is None else round(r, 2),
            "r_provider": s.provider_r, "provider_status": s.provider_status,
            "signal_id": s.signal_id, "message_id": s.message_id,
        })
    return rows


def write_outputs(out: Path, rows: list[dict], months: list[dict]) -> None:
    out.mkdir(parents=True, exist_ok=True)
    for name, data in (("hybrid_setups.csv", rows), ("hybrid_months.csv", months)):
        if data:
            with (out / name).open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(data[0]))
                w.writeheader()
                w.writerows(data)
    md = ["# Hybrid: R nostro vs provider", "",
          "| Mese | Canale | Setup | P/L | R nostro | Setup provider | R provider | "
          "Abbinati | R provider abbinati |", "|---|---|---|---|---|---|---|---|---|"]
    md += [f"| {m['month']} | {m['channel']} | {m['setups']} | {m['pnl']:.0f} | {m['r_ours']:+.1f} | "
           f"{m['provider_setups']} | {m['r_provider_all']:+.1f} | {m['matched']} | "
           f"{m['r_provider_matched']:+.1f} |" for m in months]
    md += ["", "| Apertura UTC | Canale | Simbolo | Dir | Gambe | TP max | P/L | R nostro | R provider |",
           "|---|---|---|---|---|---|---|---|---|"]
    md += [f"| {r['opened_utc']} | {r['channel'][-4:]} | {r['symbol']} | {r['direction']} | {r['legs']} | "
           f"{r['best_tp']} | {r['pnl']:.0f} | {'' if r['r_ours'] is None else f'{r['r_ours']:+.2f}'} | "
           f"{'' if r['r_provider'] is None else f'{r['r_provider']:+.2f}'} |" for r in rows]
    (out / "hybrid_report.md").write_text("\n".join(md) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--journal", type=Path, nargs="+", required=True)
    ap.add_argument("--events", type=Path)
    ap.add_argument("--provider", type=Path)
    ap.add_argument("--month", help="YYYY-MM: solo i setup aperti in quel mese")
    ap.add_argument("--out", type=Path, default=Path("hybrid_report"))
    a = ap.parse_args(argv)
    setups = load_journal(a.journal)
    if a.month:
        setups = {k: s for k, s in setups.items() if s.opened.strftime("%Y-%m") == a.month}
    attach_message_ids(setups, a.events)
    provider = json.loads(a.provider.read_text(encoding="utf-8")) if a.provider else []
    if a.month:
        provider = [r for r in provider if (r.get("opened_at") or "")[:7] == a.month]
    attach_provider(setups, provider)
    rows = setup_rows(setups)
    months = monthly(setups, provider)
    write_outputs(a.out, rows, months)
    for m in months:
        print(f"{m['month']} {m['channel']}: {m['setups']} setup, P/L {m['pnl']:.0f}, R nostro {m['r_ours']:+.1f}"
              f" | provider {m['provider_setups']} setup {m['r_provider_all']:+.1f} R"
              f" (abbinati {m['matched']}: {m['r_provider_matched']:+.1f} R)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
