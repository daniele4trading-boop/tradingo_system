"""Interprete LLM dei messaggi di gestione Hybrid (Gold e Forex): solo SHADOW.

Riusa il trasporto e il prompt utente di ``ivan_interpreter`` con un prompt di
sistema dedicato. Il bridge logga l'azione che l'LLM avrebbe eseguito accanto a
quella del parser regex (evento ``LLM_SHADOW``/``LLM_NONE``) e non scrive mai
segnali: serve a misurare l'accordo prima di qualsiasi uso live.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from ivan_interpreter import (
    Completer,
    InterpreterConfig,
    _extract_json,
    anthropic_complete,
    build_user_prompt,
)

log = logging.getLogger("tradingo")

HYBRID_ACTIONS = (
    "NONE",         # risultati, commenti, condizionali, gestione "per chi vuole"
    "WAIT",         # attendere / pronti a intervenire
    "CLOSE_ALL",    # chiudiamo qui/tutto, anticipiamo TP1/TP2/lo stop
    "BE_ALL",       # stop a pareggio su tutte le gambe
    "MOVE_SL",      # nuovo SL a prezzo esplicito
    "CUT_SL",       # tagliamo lo stop a -N pips o -N R
    "REDUCE_RISK",  # low risk / rischio a metà su posizioni già aperte
)

HYBRID_SYSTEM_PROMPT = """Sei l'interprete dei messaggi di gestione dei canali Telegram "Hybrid" (oro e forex).
Il provider pubblica un setup (BUY/SELL simbolo prezzo, SL, TP1..TP3, TP3 spesso "open") e poi dà, in italiano
colloquiale e talvolta su più messaggi consecutivi, indicazioni sulle posizioni già aperte. Noi copiamo il setup
con 2-3 gambe (T1..T3, una per TP) allo stesso ingresso.

Traduci l'INSIEME dei messaggi recenti (l'ultimo è il più importante) in UNA sola azione tra:
- NONE: risultati o cronaca ("TP1 preso", "+120 pips", "stop preso", "chiuso in profitto"), commenti di mercato,
  promozioni, domande, screenshot, nuovi setup completi.
- WAIT: invito ad attendere o avviso condizionale ("se rompe 4050 chiudiamo", "pronti a uscire", "valutiamo").
- CLOSE_ALL: chiusura immediata dell'intero setup: "chiudiamo qui", "chiudiamo tutto", "noi anticipiamo il TP1",
  "anticipiamo il TP2", "anticipiamo lo stop", "usciamo".
- BE_ALL: stop a pareggio/entry/BE su tutte le posizioni.
- MOVE_SL: nuovo stop a un prezzo esplicito (price).
- CUT_SL: "tagliamo lo stop a -60 pips" (cut_amount=60, cut_unit="PIPS") o "a -0,5R" (cut_amount=0.5, cut_unit="R").
- REDUCE_RISK: "low risk", "rischio a metà", "dimezziamo il rischio" riferito al setup GIÀ aperto (fraction=0.5).

Regole:
- Ipotesi, condizionali e consigli facoltativi ("chi vuole può...", "se fossi in voi", "potremmo") NON sono ordini:
  WAIT o NONE.
- La gestione personale del provider raccontata al passato ("io ho chiuso", "abbiamo preso TP2") è NONE,
  salvo che sia formulata come istruzione al canale ("noi anticipiamo il TP1" = CLOSE_ALL).
- Se sotto AZIONI GIÀ ESEGUITE compare un'azione, i messaggi che la ripetono o commentano sono NONE.
- Nel dubbio NONE con confidenza bassa.
- Rispondi SOLO con JSON: {"action": ..., "price": ..., "cut_amount": ..., "cut_unit": ..., "fraction": ...,
  "confidence": 0.0-1.0, "reason": "breve motivazione in italiano"}. Campi non pertinenti: null."""


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", ".")) if v is not None else None
    except ValueError:
        return None


@dataclass
class HybridInterpretation:
    action: str = "NONE"
    price: float | None = None
    cut_amount: float | None = None
    cut_unit: str | None = None
    fraction: float | None = None
    confidence: float = 0.0
    reason: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_model_json(cls, data: dict) -> HybridInterpretation:
        action = str(data.get("action") or "NONE").upper()
        if action not in HYBRID_ACTIONS:
            action = "NONE"
        price, cut, frac = _num(data.get("price")), _num(data.get("cut_amount")), _num(data.get("fraction"))
        cut = abs(cut) if cut is not None else None  # "-60 pips" e "60 pips" sono lo stesso taglio
        unit = str(data.get("cut_unit") or "").upper() or None
        unit = "PIPS" if unit and unit.startswith("PIP") else unit
        conf = max(0.0, min(1.0, _num(data.get("confidence")) or 0.0))
        if (action == "MOVE_SL" and price is None) or (
                action == "CUT_SL" and (cut is None or cut <= 0 or unit not in ("PIPS", "R"))):
            action, conf = "NONE", 0.0
        if action == "REDUCE_RISK":
            frac = frac if frac and 0 < frac < 1 else 0.5
        return cls(action, price, cut, unit, frac, conf,
                   str(data.get("reason") or ""), data)


class HybridInterpreter:
    def __init__(self, cfg: InterpreterConfig, completer: Completer | None = None):
        self.cfg = cfg
        self._complete = completer or anthropic_complete

    def interpret(self, messages: list[str], trade: dict | None,
                  executed: list[str] | None = None) -> HybridInterpretation:
        msgs = [m for m in messages if m and m.strip()][-self.cfg.context_messages:]
        if not msgs:
            return HybridInterpretation()
        try:
            text = self._complete(HYBRID_SYSTEM_PROMPT, build_user_prompt(msgs, trade, executed), self.cfg)
            res = HybridInterpretation.from_model_json(_extract_json(text))
        except Exception as e:  # noqa: BLE001 - rete, JSON, chiave: mai bloccare il bridge
            log.warning(f"[HYBRID_LLM] errore interprete: {e}")
            return HybridInterpretation(reason=f"errore: {e}")
        if res.action not in ("NONE", "WAIT") and res.confidence < self.cfg.min_confidence:
            return HybridInterpretation(reason=f"low_conf:{res.action}", raw=res.raw)
        return res


def hybrid_interpretation_to_signal(
    res: HybridInterpretation, ch: dict, trade: dict | None, raw_message: str,
    cut_sl: Callable[[dict, float | None, str], float | None],
) -> dict | None:
    """Payload che l'interprete avrebbe scritto (stesso contratto del parser Hybrid)."""
    if res.action in ("NONE", "WAIT") or not trade:
        return None
    base = {"symbol": trade["symbol"], "direction": trade["direction"], "magic_base": ch["magic_base"],
            "raw_message": raw_message, "source": "llm", "llm_reason": res.reason}
    if trade.get("signal_id"):
        base["signal_id"] = trade["signal_id"]
    if res.action == "CLOSE_ALL":
        return {"action": "CLOSE_ALL_SYMBOL", **base}
    if res.action == "BE_ALL":
        return {"action": "CHECK_AND_BE", "tp_index": 1, "be_price": trade.get("entry"), **base}
    if res.action == "REDUCE_RISK":
        return {"action": "REDUCE_RISK", "fraction": res.fraction, **base}
    new_sl = res.price if res.action == "MOVE_SL" else cut_sl(trade, res.cut_amount, res.cut_unit or "")
    if new_sl is None:
        return None
    return {"action": "UPDATE_SL", "new_sl": new_sl, "close_if_crossed": True, **base}
