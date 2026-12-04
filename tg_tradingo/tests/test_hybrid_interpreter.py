"""Interprete Hybrid: solo test offline con risposte finte (nessuna chiamata Anthropic)."""
from __future__ import annotations

import json

import pytest

import tradingo_bridge as tb
from hybrid_interpreter import HybridInterpreter, hybrid_interpretation_to_signal
from ivan_interpreter import InterpreterConfig, IvanMessageBuffer

CH = {"id": "CH_HYBRIDGOLD", "magic_base": 15000}
TRADE = {"symbol": "XAUUSD", "direction": "BUY", "entry": 4000.0, "sl": 3990.0, "tp_levels": [4010.0, 4020.0]}


def _run(reply: dict | str, messages: list[str], trade: dict | None = TRADE, executed=None):
    seen: dict = {}

    def fake(system: str, user: str, cfg: InterpreterConfig) -> str:
        seen.update(system=system, user=user)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)

    res = HybridInterpreter(InterpreterConfig(enabled=True), fake).interpret(messages, trade, executed)
    return res, hybrid_interpretation_to_signal(res, CH, trade, messages[-1], tb._hybrid_cut_sl), seen


@pytest.mark.parametrize("msg", ["Noi anticipiamo il TP1", "anticipiamo lo stop", "Chiudiamo qui"])
def test_close_all(msg):
    _, sig, _ = _run({"action": "CLOSE_ALL", "confidence": 0.9}, [msg])
    assert (sig["action"], sig["symbol"], sig["direction"], sig["magic_base"]) == (
        "CLOSE_ALL_SYMBOL", "XAUUSD", "BUY", 15000)


def test_cut_stop_pips_and_r():
    _, sig, _ = _run({"action": "CUT_SL", "cut_amount": -60, "cut_unit": "pips", "confidence": 0.9},
                     ["Tagliamo lo stop a -60 pips"])
    assert (sig["action"], sig["new_sl"], sig["close_if_crossed"]) == ("UPDATE_SL", 3994.0, True)
    _, sig, _ = _run({"action": "CUT_SL", "cut_amount": "0,5", "cut_unit": "R", "confidence": 0.9},
                     ["stop a -0,5R"])
    assert sig["new_sl"] == 3995.0


def test_reduce_risk_and_be():
    _, sig, _ = _run({"action": "REDUCE_RISK", "confidence": 0.9}, ["Low risk"])
    assert (sig["action"], sig["fraction"]) == ("REDUCE_RISK", 0.5)
    _, sig, _ = _run({"action": "BE_ALL", "confidence": 0.9}, ["stop a BE"])
    assert (sig["action"], sig["be_price"]) == ("CHECK_AND_BE", 4000.0)


@pytest.mark.parametrize("reply", [
    {"action": "WAIT", "confidence": 0.9},                      # condizionale
    {"action": "NONE", "confidence": 0.9},                      # cronaca/TP preso
    {"action": "CLOSE_ALL", "confidence": 0.4},                 # ambiguo: confidenza bassa
    {"action": "MOVE_SL", "price": None, "confidence": 0.9},    # SL senza prezzo
    {"action": "CUT_SL", "cut_amount": 60, "confidence": 0.9},  # unità mancante
    {"action": "BUY_MORE", "confidence": 0.9},                  # azione sconosciuta
    "non è json",
    RuntimeError("credito esaurito"),
])
def test_hypothetical_ambiguous_or_errors_do_nothing(reply):
    _, sig, _ = _run(reply, ["se rompe 4050 chiudiamo"])
    assert sig is None


def test_no_open_setup_no_signal():
    _, sig, _ = _run({"action": "CLOSE_ALL", "confidence": 0.9}, ["chiudiamo qui"], trade=None)
    assert sig is None


def test_prompt_has_setup_context_and_consecutive_messages():
    _, _, seen = _run({"action": "NONE", "confidence": 0.9}, ["TP1 preso", "noi anticipiamo il TP2"],
                      executed=["CLOSE_ALL_SYMBOL"])
    assert "Hybrid" in seen["system"]
    assert "SETUP APERTO: BUY XAUUSD entry 4000.0 SL 3990.0" in seen["user"]
    assert "[1] TP1 preso" in seen["user"] and "[2] noi anticipiamo il TP2" in seen["user"]
    assert "AZIONI GIÀ ESEGUITE" in seen["user"]


def test_buffer_context_for_consecutive_messages():
    buf = IvanMessageBuffer()
    buf.push(100.0, 1, "TP1 preso")
    buf.push(101.0, 2, "noi anticipiamo il TP2")
    context, pending = buf.take_pending(102.0)
    assert context == ["TP1 preso", "noi anticipiamo il TP2"] and pending[-1] == 2
