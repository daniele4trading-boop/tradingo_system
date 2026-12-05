"""Replay offline dei messaggi GOLD CLUB ITALY (VIP) attraverso ``parser_gold_club``.

Legge lo storico (``docs/fixtures/goldclub_history.jsonl``: un messaggio per
riga con il testo finale, già editato), lo passa in ordine cronologico al
parser come NEW alla data del messaggio e scrive una tabella Markdown con
azione emessa / motivo dello scarto. Nessuna scrittura di segnali.

Uso:
    python tools/goldclub_replay.py [--history FILE] [--from 2026-11-28] [--to 2026-12-04] \
        [--out docs/GOLDCLUB_REPLAY.md] [--all]

Limite: Telegram restituisce solo l'ultima versione di un messaggio editato,
quindi il replay vede ogni setup già nella sua forma finale (il bridge live
vede MSG + EDIT e trasforma l'EDIT di un setup aperto in UPDATE_OPEN levels_only).
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import tradingo_bridge as tb
from bridge_core import apply_lot_rules, validate_signal

DEFAULT_HISTORY = ROOT / "docs" / "fixtures" / "goldclub_history.jsonl"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record.getMessage())


def _channel_cfg() -> dict:
    cfg = json.loads((ROOT / "tradingo_config.example.json").read_text(encoding="utf-8"))
    return next(c for c in cfg["channels"] if c["id"] == "CH_GOLDCLUB")


def _reason(logs: list[str]) -> str:
    for line in reversed(logs):
        if "(" in line and ")" in line and line.rfind("(") < line.find(":", line.rfind("(")):
            tag = line[line.rfind("(", 0, line.find(":", line.rfind("(")) + 1) + 1:]
            tag = tag.split(")")[0]
            if tag.isupper() and "_" in tag or tag in ("OPTIONAL", "INCOMPLETE"):
                return tag
    for line in reversed(logs):
        if "attendo" in line:
            return "WAIT_LEVELS"
        if "senza cambi" in line:
            return "EDIT_NO_CHANGE"
        if "senza setup recente" in line:
            return "NO_RECENT_SETUP"
        if "già aperta" in line:
            return "ENTRY_FIX_AFTER_OPEN"
        if "incoerente" in line:
            return "LEVELS_INCOHERENT"
    return ""


def classify_ignored(text: str) -> str:
    u = tb.fold_accents(text.upper())
    if not u.strip():
        return "MEDIA_ONLY"
    if tb.re.search(r"\bTP\s*\d?\b.*\b(?:HIT|RAGGIUNT|SFONDAT|PRESO)|\b(?:HIT|SFONDAT)\w*\s+TP", u):
        return "RESULT_TP"
    if tb.re.search(r"STOPPAT|\bSL\s+(?:HIT|PRESO)|STOP\s+LOSS\s+HIT|PRESO\s+SL|\bSTOP\s+RAGAZZI", u):
        return "RESULT_SL"
    return "INFO"


def replay(rows: list[dict], ch: dict) -> list[dict]:
    tb.gc_reset_state()
    cap = _Capture()
    old_level = tb.log.level
    old_handlers = list(tb.log.handlers)
    for h in old_handlers:
        tb.log.removeHandler(h)
    tb.log.addHandler(cap)
    tb.log.propagate = False
    tb.log.setLevel(logging.DEBUG)
    out: list[dict] = []
    try:
        for r in rows:
            ts = datetime.fromisoformat(r["date"]).timestamp()
            cap.records.clear()
            sig = tb.parser_gold_club(
                r.get("text") or "", ch, None,
                reply_to=r.get("reply_to"), msg_id=r["id"], is_edit=False,
                msg_ts=ts, now=ts,
            )
            row = {"id": r["id"], "date": r["date"][:16].replace("T", " "),
                   "text": (r.get("text") or "").replace("\n", " / "), "action": "", "detail": "",
                   "outcome": "", "reason": ""}
            if sig:
                sig = dict(sig)
                apply_lot_rules(sig, ch)
                ok, why = validate_signal(sig)
                row["action"] = sig["action"]
                if sig["action"] in ("OPEN", "UPDATE_OPEN"):
                    row["detail"] = (f"{sig['direction']} {sig['symbol']} @{sig.get('entry')} "
                                     f"TP={sig.get('tp_levels')} SL={sig.get('sl')} "
                                     f"{sig.get('trades', '')}x{sig.get('fixed_lot', '')}")
                else:
                    row["detail"] = f"{sig.get('symbols') or sig.get('symbol')}"
                row["outcome"] = "EMESSO" if ok else "SCARTATO_VALIDAZIONE"
                row["reason"] = "" if ok else why
                if not ok and sig["action"] == "OPEN":
                    tb.gc_forget_signal(ch, r["id"])
            else:
                row["outcome"] = "IGNORATO"
                row["reason"] = _reason(cap.records) or classify_ignored(r.get("text") or "")
            out.append(row)
    finally:
        tb.log.removeHandler(cap)
        for h in old_handlers:
            tb.log.addHandler(h)
        tb.log.setLevel(old_level)
    return out


def render(rows: list[dict], show_all: bool) -> str:
    cnt = Counter((r["outcome"], r["action"] or r["reason"]) for r in rows)
    lines = ["| # | Data (UTC) | Messaggio | Esito | Azione / motivo | Dettaglio |",
             "|---|---|---|---|---|---|"]
    for r in rows:
        if not show_all and r["outcome"] == "IGNORATO" and r["reason"] in ("INFO", "MEDIA_ONLY"):
            continue
        txt = r["text"][:90].replace("|", "/")
        lines.append(f"| {r['id']} | {r['date']} | {txt} | {r['outcome']} | "
                     f"{r['action'] or r['reason']} | {r['detail']} |")
    summary = ["| Esito | Azione / motivo | N |", "|---|---|---|"]
    for (o, a), n in sorted(cnt.items()):
        summary.append(f"| {o} | {a} | {n} |")
    head = ("# Replay GOLD CLUB ITALY (VIP)\n\n"
            "Generato da `tools/goldclub_replay.py` su `docs/fixtures/goldclub_history.jsonl` "
            "(testo finale dei messaggi, parser `gold_club`, lotti di `tradingo_config.example.json`). "
            "Interpretazione in [`GOLDCLUB.md`](GOLDCLUB.md).\n\n")
    return head + "\n".join(summary) + "\n\n" + "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--history", type=Path, default=DEFAULT_HISTORY)
    ap.add_argument("--from", dest="d_from", default="0000-00-00")
    ap.add_argument("--to", dest="d_to", default="9999-99-99")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--all", action="store_true", help="includi anche INFO/MEDIA_ONLY")
    a = ap.parse_args()
    rows = [json.loads(x) for x in a.history.read_text(encoding="utf-8").splitlines() if x.strip()]
    rows.sort(key=lambda r: r["date"])
    res = replay(rows, _channel_cfg())
    res = [r for r in res if a.d_from <= r["date"][:10] <= a.d_to]
    md = render(res, a.all)
    if a.out:
        a.out.write_text(md, encoding="utf-8")
    else:
        sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
